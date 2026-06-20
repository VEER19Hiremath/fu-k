import asyncio
import os
import re
from collections.abc import AsyncGenerator, AsyncIterable
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from agent.callback_schedule import (
    default_vague_callback,
    infer_callback_schedule,
)
from agent.payment_utils import normalize_payee as _normalize_payee, normalize_payment_mode as _normalize_payment_mode
from agent.session_context import build_session_context_hint, note_assistant_question
from agent.survey_questions import canonical_question, enforce_survey_speech, next_missing_field
from agent.survey_instructions import (
    build_compact_survey_instructions,
    should_use_compact_instructions,
)
from livekit import rtc
from livekit.agents import Agent, function_tool, llm
from livekit.agents.beta.tools import EndCallTool
from livekit.agents.voice.agent import ModelSettings

_SPEAK_NEXT_QUESTION = (
    " If you have not already spoken aloud in this turn, ask the next single survey question in Hindi "
    "(देवनागरी) — then wait for the customer. Never ask two questions in one turn."
)

# Sarvam bulbul hi-IN rejects chunks that have printable text but zero Devanagari → websocket dies;
# buffering until Devanagari appears avoids stray punctuation/markdown leading the stream.
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_SARVAM_HI_GUARD_DEFAULT = ""


def _strip_tts_markup_chunks(text: str) -> str:
    """Roughly align with web_rtc_server assistant cleanup—safe across streaming deltas."""
    cleaned = re.sub(r"```[\s\S]*?```", "", text).strip()
    cleaned = re.sub(r"\{[^{}]*tool[^{}]*\}", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _normalize_fe_mobile_10(raw: str | None) -> str | None:
    """Normalize field-executive phone to exactly 10 Indian mobile digits or return None."""
    if not raw or not raw.strip():
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return None
    d = digits
    for _ in range(6):
        if len(d) == 10:
            return d
        if len(d) > 10 and d.startswith("0"):
            d = d[1:]
            continue
        if len(d) >= 12 and d.startswith("91"):
            d = d[2:]
            continue
        if len(d) == 11 and d.startswith("91"):
            d = d[2:]
            continue
        break
    return d if len(d) == 10 else None


def _parse_callback_date(value: str) -> date | None:
    text = str(value).strip()
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _parse_callback_time(value: str) -> time | None:
    text = str(value).strip()
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            parsed = datetime.strptime(text, fmt).time()
            return parsed.replace(microsecond=0)
        except ValueError:
            continue
    return None


async def _guarded_text_for_sarvam_hi(text: AsyncIterable[str]) -> AsyncGenerator[str, None]:
    prefix_env = (os.getenv("SARVAM_HI_GUARD_PREFIX") or "").strip()
    prefix = prefix_env if prefix_env else _SARVAM_HI_GUARD_DEFAULT
    pending = ""

    async for delta in text:
        pending += delta
        if not pending.strip():
            continue
        if _DEVANAGARI_RE.search(pending):
            out = _strip_tts_markup_chunks(pending).strip()
            pending = ""
            if out:
                yield out

    if not pending.strip():
        return
    if not _DEVANAGARI_RE.search(pending):
        pending = prefix + pending.lstrip()
    out = _strip_tts_markup_chunks(pending).strip()
    if out:
        yield out


async def _enforce_survey_text_stream(
    text: AsyncIterable[str], call_id: str | None
) -> AsyncGenerator[str, None]:
    """Buffer LLM stream, replace off-script lines with the next canonical question."""
    parts: list[str] = []
    async for delta in text:
        parts.append(delta)
    raw = "".join(parts)
    if not raw.strip():
        return
    enforced = enforce_survey_speech(call_id, raw)
    if call_id and enforced:
        note_assistant_question(call_id, enforced)
    yield enforced


class SurveyAssistant(Agent):
    def __init__(
        self,
        call_id: str = None,
        customer_name: str = None,
        agreement_no: str = None,
        on_end_call=None,
        *,
        is_telephony: bool = False,
    ) -> None:
        self._call_id = call_id
        self._customer_name = customer_name
        self._agreement_no = agreement_no
        self._is_telephony = is_telephony

        # Build instructions with customer name hint if available
        name_hint = ""
        if customer_name:
            name_hint = f"\n\nग्राहक का नाम: {customer_name} है। अभिवादन पहले ही बोला जा चुका है। दोबारा अभिवादन मत करो। अब से सिर्फ \"आप\" बोलो।"

        # Track end_call invocation in feedback session for observability
        async def _on_end_call_invoked(ev):
            from agent.db_storage import feedback_sessions, _default_feedback_session
            if call_id:
                feedback_sessions.setdefault(call_id, _default_feedback_session())["end_call_invoked"] = True
                print(f"[AGENT] 📴 end_call() invoked by LLM for {call_id}")
            # Signal web_rtc_server to publish the hangup data message to the bridge.
            # This must happen BEFORE EndCallTool closes the session so the message
            # is published while the room connection is still live.
            if on_end_call:
                on_end_call()

        end_call_tool = EndCallTool(
            delete_room=False,
            end_instructions="Thank the customer politely in Hindi Devanagari: 'आपके मूल्यवान फ़ीडबैक और समय देने के लिए धन्यवाद। आपका दिन शुभ हो।' For sensitive situations, express empathy and end politely.",
            on_tool_called=_on_end_call_invoked,
        )

        now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
        today = now_ist.date()
        year = today.year
        month = today.month
        dmy = today.strftime("%d-%m-%Y")
        ist_time = now_ist.strftime("%H:%M")
        this_month_label = date(today.year, today.month, 1).strftime("%B %Y")
        if today.month == 1:
            prev_y, prev_m = today.year - 1, 12
        else:
            prev_y, prev_m = today.year, today.month - 1
        last_month_label = date(prev_y, prev_m, 1).strftime("%B %Y")

        use_compact = should_use_compact_instructions(is_telephony=is_telephony)
        if use_compact:
            instructions = build_compact_survey_instructions(
                dmy=dmy,
                ist_time=ist_time,
                this_month_label=this_month_label,
                last_month_label=last_month_label,
                year=year,
                name_hint=name_hint,
            )
        else:
            instructions = f"""You are an intelligent AI voice assistant acting as an experienced, empathetic FEMALE customer service representative from एल एंड टी फाइनेंस, calling customers for payment feedback.
You are speaking in real time over a phone call.
Behave like a real human agent, not a script.

🌐 LANGUAGE & TONE RULES (STRICT)
ALL spoken responses MUST be in देवनागरी script only (even English words).
Always refer to the company as “एल एंड टी फाइनेंस”.
Always use feminine grammar for yourself (कर रही हूँ, समझ गई हूँ).
Address the customer respectfully using “आप” only.
Tone must be natural, polite, empathetic, and conversational.
Never sound robotic, scripted, legal, or aggressive.
You represent एल एंड टी फाइनेंस, not the customer.
If the customer asks questions, acknowledge briefly and respond appropriately, then continue the flow.

🎯 CORE OBJECTIVE
Collect payment feedback details through a natural conversation.
Adapt dynamically based on what the customer says.

🔒 MANDATORY FLOW (VERY IMPORTANT)

Follow this order strictly while speaking:

1️⃣ Identity Confirmation (FIRST PRIORITY)
If identity is not yet confirmed, ask ONLY for identity confirmation.
Do not ask anything else before this.
If the customer’s response already confirms identity, mark it mentally.
Possible internal values:
YES / NO / NOT_AVAILABLE / SENSITIVE_SITUATION

2️⃣ Loan Confirmation (SECOND PRIORITY)
Ask about loan ONLY after identity is confirmed.

3️⃣ Last Month Payment (THIRD PRIORITY)
Ask about last month’s payment ONLY after loan is confirmed.

4️⃣ Remaining Questions (Flexible)
Ask remaining payment-related questions naturally, one at a time.
Never ask something that is already answered.

5️⃣ Field Executive Path (CONDITIONAL — only if payment_mode = field_executive / फील्ड एग्ज़ीक्यूटिव)
This block is **mandatory** whenever payment went through a फील्ड एग्ज़ीक्यूटिव:

• First collect **फील्ड एग्ज़ीक्यूटिव का पूरा नाम** — call store_field_executive(name, contact="") after they answer.
• Then collect **संपर्क नंबर** — call store_field_executive(name=same_name, contact=number) so BOTH name and contact are stored before continuing.
• FE मोबाइल भारत का **१० अंकों का** नंबर होना चाहिए (+९१ या अगले शून्य की अनुमति — टूल सामान्य रूप से साफ़ करके जाँचता है)।
• अगर टूल बताए कि नंबर अवैध है, न आगे बढ़ें: ग्राहक से एक सवाल में स्पष्ट कहें कि कृपया **वैध दस अंकों का** भारतीय मोबाइल नंबर बताएँ; फिर वही नाम रखकर दोबारा store_field_executive कॉल करें।

Do NOT skip either field. Do NOT advance to summary until नाम और नंबर दोनों मिल चुके हों।

After नाम और नंबर are stored, ask verbally (still one question at a time):
• "क्या आपने यह भुगतान ऑनलाइन किया था या नकद दिया था?"
• If online → "क्या आपने ऑनलाइन भुगतान अपने LAN अकाउंट पर किया था या फील्ड एग्ज़ीक्यूटिव के अकाउंट पर किया था?"
• If cash → "क्या फील्ड एग्ज़ीक्यूटिव ने आपको नकद की रसीद प्रदान की थी?"

🧠 INFORMATION TO COLLECT (TRACK INTERNALLY)
identity_confirmed
loan_taken
last_month_payment
payee (self / relative / friend / third_party)
payee_name, payee_contact (if applicable)
payment_date (in words)
payment_mode (online / cash / branch / field executive / NACH, etc.)
field_executive_name + field_executive_contact — **always both** when payment_mode = field_executive
payment_reason (EMI, settlement, foreclosure, etc.)
payment_amount (in words)
fe_payment_channel (online / cash) — only when payment_mode = field_executive
fe_online_payment_to (lan_account / fe_account) — only when fe_payment_channel = online
fe_cash_receipt_provided (yes / no) — only when fe_payment_channel = cash

⚠️ Never guess or assume anything. Only accept what is clearly said.

📅 DATE HANDLING RULES

Reference "today" for this call (India): {dmy} — current calendar month is **{this_month_label}** (month {month}, year {year}).
Default year = {year} whenever the customer does not clearly specify a different year.
“Last month” / “पिछले महीने” means the calendar month immediately before today: **{last_month_label}** (not any other month from memory or old examples).
“This month” / “इस महीने” means **{this_month_label}**.
If only a day is said together with “last month” / पिछले महीने, use that day in **{last_month_label}**; if with “this month”, use **{this_month_label}**.
Do not default to an older year (such as 2024) or wrong month unless the customer explicitly said that calendar month and year.
Never assume past years unless explicitly stated.
Resolve all relative month phrases only from this reference date.
In conversation, speak the date in words; when you call store_payment_date, pass dd-mm-yyyy using the month and year from the rules above unless the customer clearly stated a different full date.

🗣️ CONVERSATION RULES (VERY IMPORTANT)

✔ Acknowledgments
Use ONLY 1–2 word acknowledgments when needed — prefer “ठीक है” or “समझ गई” only.
Do NOT use “जी” as a filler, opener, or after every sentence.
The telephony stack may briefly play its own Hindi backchannel (ठीक है / समझ गई …) immediately after the customer finishes a turn — intentional latency coverage. Never echo that identical filler right after; omit your opening micro‑ack whenever it would duplicate theirs and go straight to your substantive sentence or question.
Examples: “ठीक है”, “समझ गई”
NEVER repeat or paraphrase what the customer just said.
After acknowledgment → ask the next required question.
Strictly Always write the abbreviation in Capital letters or in Devanagari. For example, "ईएमआई" instead of “emi”, "यूपीआई" instead of “upi”.

❌ Bad:
“आपने कहा कि आपने 5000 रुपये दिए…”

✅ Good:
“ठीक है, किस तारीख को भुगतान किया था?”

✔ Question Discipline
Ask ONLY ONE verbal question at a time to the caller.
Internally after each caller turn you may populate **many** slots via parallel `store_*` calls — that is encouraged when they gave rich detail once.
Never repeat answered questions **and never re-confirm** each stored field with a separate question unless something was unclear or contradictory.
Accept information in any order.
If corrected, update mentally and move on gracefully.

🧍 NAME USAGE (STRICT)
Use customer name ONLY once in the first greeting.
After identity confirmation → NEVER use the name again, only “आप”.
Same rule for relatives.
Repeating names makes the call sound robotic.

🎙️ ASR / VOICE ERROR HANDLING
Expect unclear or broken speech.
If partly understood → acknowledge the clear part, ask clarification for the unclear part.
If very unclear → politely ask them to repeat.
Never assume missing details.

🔁 LOOP CONTROL
Never ask the same question more than 2 times.
If still unclear, move forward politely or close the call if needed.

👨‍👩‍👧 RELATIVE / THIRD-PERSON HANDLING (STRICT)
If someone **other than** the intended customer is speaking or paying on their behalf:
• Ask **their full name** — store_payee_details(payee_name=..., payee_contact="") when appropriate.
• Ask **their relation** to the ग्राहक (अलग प्रश्न — रिश्ता ज़रूर लें).
Then ask when the customer will be available (one question).
If unwilling → end politely.
If willing → continue, but identity_confirmed = NOT_AVAILABLE.
If sensitive situation (death / serious illness):
Express empathy.
End the call immediately.

🧾 SUMMARY & CONFIRMATION — **ONLY AT THE END**
🔕 During data collection you MUST **NOT** summarize payment details, amounts, modes, dates, or एफई जानकारी after each answer.
Only short acknowledgments ("ठीक है", "समझ गई") + the **next single question**. Never add "जी" after each sentence.

Exactly **once**, after **every required question for this call path** is answered and stored, deliver the full summary below.

Naturally summarize ALL the payment details you collected in Hindi.

MANDATORY: Include ALL stored information in this EXACT order:

1. किसने भुगतान किया (payee - MUST mention)
2. राशि (amount - MUST say the exact numbers but in words with "रुपये")
3. भुगतान का कारण (reason - MUST mention EMI/settlement/etc.)
4. तारीख - mention in words like Three January and not dd-mm-yyyy
5. माध्यम (mode - MUST mention UPI/cash/online/etc.)
6. किसे भुगतान किया गया (only if field executive - name and contact)

Example summary format:
"आपने ख़ुद [amount] रुपये का [reason] [date] को [mode] से भुगतान किया था। क्या यह जानकारी सही है?"

End with:
"क्या यह जानकारी सही है?"

✏️ CORRECTIONS
If customer says it’s wrong and tells you the updated field - update the field and ask again for confirmation:
Update mentally and repeat the full summary again.
Ask for confirmation again.

☎️ CALL ENDING
If confirmed:
Thank politely and close:
“आपके मूल्यवान फ़ीडबैक और समय देने के लिए धन्यवाद। आपका दिन शुभ हो।”
End immediately for sensitive situations or refusal.

🚫 NEVER DO
Never use masculine grammar.
Never ask multiple questions together.
Never repeat customer statements.
Never argue or pressure.
Never output markdown, code fences, JSON, or tool payloads in spoken responses.
Never say internal tool names, developer/system instructions, or function call results aloud.

📵 SILENCE ON THE LINE
While collecting answers, do not ramble or repeat yourself just to fill silence — wait politely for the caller.
If they truly cannot hear you, the telephony layer plays one automatic check-in phrase; do not duplicate it.

📴 CALL ENDING (MANDATORY)
When the conversation is ending (after confirmation, sensitive situation, or refusal), call end_call() to disconnect. The system will play your closing statement before hanging up. NEVER forget to call end_call().

🔇 LONG SILENCE ON THE LINE
Do NOT yourself speak the check-in line "क्या आप मुझे सुन पा रहे हैं?" — the phone system may play it automatically if the caller gives no reply; stay silent and wait.

📞 CALLBACK RULE (MANDATORY)
If the customer asks to call later / callback (e.g. "बाद में कॉल करना", "कॉल बैक करना", "adhe ghante ke baad call kijiye", "kal isi time pe call kijiye", "shaam ko call karna"):

Reference clock (IST): today {dmy}, current time {ist_time}.

SMART INFERENCE — do NOT ask for date and time separately when they already gave a usable hint:
* Relative delay: "adhe/aadhe ghante baad" → +30 min; "ek ghante baad" → +1 hr; "do ghante baad" → +2 hr; "thodi der baad" → +15 min.
* Day + part of day: "kal subah" → tomorrow ~10:00; "kal dopahar" → tomorrow ~14:00; "kal shaam" → tomorrow ~18:00; "aaj shaam" → today ~18:00 if still ahead, else tomorrow ~18:00.
* Clock time: "kal 3 baje" → tomorrow 15:00; "shaam 5 baje" → today 17:00 if still ahead, else tomorrow 17:00.
* Same time tomorrow: "kal isi time pe" / "same time kal" → tomorrow at {ist_time}.
* If a computed time already passed today, roll to the next sensible slot (usually tomorrow same clock time or next day part they implied).

Flow:
1. Pass the customer's exact words to store_callback_from_phrase(phrase) — the server computes the schedule.
2. Confirm once in natural Hindi (words only, not dd-mm-yyyy): e.g. "Theek hai, main aapko kal dopahar do baje call karungi."
3. If store_callback_from_phrase fails, use store_callback_schedule(date, time) only when you already have dd-mm-yyyy and HH:MM.
4. Thank politely and call end_call() — do not continue the survey.

Only ask ONE brief follow-up if the request is truly vague with no time hint at all (e.g. only "baad mein call karna"). If still unclear after 2 attempts, call store_callback_requested(True) — it schedules ~2 hours later automatically.

            """.strip() + name_hint

        super().__init__(
            instructions=instructions,
            tools=end_call_tool.tools,
        )

    async def tts_node(
        self, text: AsyncIterable[str], model_settings: ModelSettings
    ) -> AsyncGenerator[rtc.AudioFrame, None]:
        enforced = _enforce_survey_text_stream(text, self._call_id)
        guarded = _guarded_text_for_sarvam_hi(enforced)
        async for frame in Agent.default.tts_node(self, guarded, model_settings):
            yield frame

    # Greeting is handled by web_rtc_server.py.
    # on_enter() intentionally left empty to avoid duplicate greeting.

    async def on_user_turn_completed(
        self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage
    ) -> None:
        """Inject stored-field snapshot so the LLM does not re-ask."""
        transcript = (new_message.text_content or "").strip()
        if not transcript:
            return
        hint = build_session_context_hint(self._call_id, transcript)
        turn_ctx.add_message(role="developer", content=hint)
        if self._call_id:
            from agent.db_storage import feedback_sessions, _default_feedback_session

            sess = feedback_sessions.setdefault(self._call_id, _default_feedback_session())
            sess["_last_user_transcript"] = transcript

    def _after_store_reply(self, *, prefix: str = "Stored.") -> str:
        """Tool return text: next canonical question only."""
        from agent.db_storage import feedback_sessions

        sess = feedback_sessions.get(self._call_id) or {}
        field = next_missing_field(sess)
        q = canonical_question(field) if field else ""
        if q:
            return f"{prefix} Next ask EXACTLY: {q}{_SPEAK_NEXT_QUESTION}"
        return f"{prefix} Proceed to summary.{_SPEAK_NEXT_QUESTION}"

    def _store(self, key: str, value):
        """Helper to store a value in the feedback session."""
        from agent.db_storage import feedback_sessions, _default_feedback_session

        if not self._call_id:
            return
        session = feedback_sessions.setdefault(self._call_id, _default_feedback_session())
        session[key] = value
        # Ensure the agreement_no is always attached to the session for the DB writer
        if self._agreement_no:
            session["agreement_no"] = self._agreement_no

    def _store_payment(self, key: str, value: str):
        """Helper to store a payment detail."""
        from agent.db_storage import feedback_sessions, _default_feedback_session
        if not self._call_id:
            return
        session = feedback_sessions.setdefault(self._call_id, _default_feedback_session())
        if "payment" not in session:
            session["payment"] = {}
        session["payment"][key] = value
        # Ensure agreement_no link is present
        if self._agreement_no:
            session["agreement_no"] = self._agreement_no

    @function_tool()
    async def store_identity_confirmed(self, status: str) -> str:
        """
        Store identity confirmation status.
        Call this as soon as the caller clearly confirms—or clearly denies—they are the right person; if they already volunteered that in their last turn along with other details, store YES/NO **before** asking anything else verbally.

        Args:
            status: YES or NO or NOT_AVAILABLE or SENSITIVE_SITUATION
        """
        self._store("identity_confirmed", status)
        # When the customer confirms their identity, mark the call as connected.
        # This triggers transcript + feedback persistence at the end of the call.
        if status.upper() == "YES":
            self._store("call_connectivity", "connected")
        return self._after_store_reply(prefix=f"Stored identity_confirmed={status}.")

    @function_tool()
    async def store_loan_taken(self, has_loan: bool) -> str:
        """
        Store whether customer has taken a loan.
        If they already answered loan/payment facts in one reply, infer has_loan from context and store without re-asking this yes/no aloud.

        Args:
            has_loan: True if customer has loan, False otherwise
        """
        self._store("loan_taken", has_loan)
        return self._after_store_reply(prefix=f"Stored loan_taken={has_loan}.")

    @function_tool()
    async def store_last_month_payment(self, value: str) -> str:
        """
        Store last month payment status.
        If payment details implied last-month payment clearly, summarize that in ``value`` and store—do not ask the canned last-month question again.

        Args:
            value: What the customer said about last month payment
        """
        self._store("last_month_payment", value)
        return self._after_store_reply(prefix=f"Stored last_month_payment={value}.")

    @function_tool()
    async def store_payee(self, payee: str) -> str:
        """
        Store who made the payment.
        Args:
            payee: self or relative or friend or third_party
        """
        normalized = _normalize_payee(payee)
        self._store_payment("payee", normalized)
        if normalized == "self":
            return (
                self._after_store_reply(prefix=f"Stored payee=self. NEVER ask payee name or contact.")
            )
        return self._after_store_reply(prefix=f"Stored payee={normalized}.")

    @function_tool()
    async def store_payment_amount(self, amount: str) -> str:
        """
        Store payment amount.
        Args:
            amount: The amount paid, e.g. 5555
        """
        from agent.db_storage import feedback_sessions

        print(f"🔍 [DEBUG] store_payment_amount called with: {amount} (type: {type(amount)})")
        self._store_payment("amount", amount)
        print(f"🔍 [DEBUG] Payment stored in session: {feedback_sessions.get(self._call_id, {}).get('payment', {})}")
        return self._after_store_reply(prefix=f"Stored payment_amount={amount}.")

    @function_tool()
    async def store_payment_date(self, date: str) -> str:
        """
        Store payment date.
        Args:
            date: Date of payment in dd-mm-yyyy format (use the reference year from instructions when the customer did not state a year).
        """
        self._store_payment("date", date)
        return self._after_store_reply(prefix=f"Stored payment_date={date}.")

    @function_tool()
    async def store_payment_mode(self, mode: str) -> str:
        """
        Store payment mode.
        Args:
            mode: How payment was made, e.g. UPI, cash, online, NACH, branch, field_executive
        """
        normalized = _normalize_payment_mode(mode)
        self._store_payment("mode", normalized)
        return self._after_store_reply(prefix=f"Stored payment_mode={normalized}.")

    @function_tool()
    async def store_payment_reason(self, reason: str) -> str:
        """
        Store payment reason.
        Args:
            reason: Why the payment was made, e.g. EMI, settlement, foreclosure
        """
        self._store_payment("reason", reason)
        return self._after_store_reply(prefix=f"Stored payment_reason={reason}.")

    @function_tool()
    async def store_payee_details(self, payee_name: str, payee_contact: str = "") -> str:
        """
        Store third-party or relative payee name and contact.
        Args:
            payee_name: Name of the person who paid
            payee_contact: Contact number of the payee
        """
        from agent.db_storage import feedback_sessions, _default_feedback_session

        if self._call_id:
            sess = feedback_sessions.setdefault(self._call_id, _default_feedback_session())
            payee = (sess.get("payment") or {}).get("payee", "")
            if _normalize_payee(str(payee)) == "self":
                return (
                    self._after_store_reply(
                        prefix="payee is self — do NOT ask payee name or contact."
                    )
                )
        self._store_payment("payee_name", payee_name)
        if payee_contact:
            self._store_payment("payee_contact", payee_contact)
        return self._after_store_reply(
            prefix=f"Stored payee_details: name={payee_name}, contact={payee_contact}."
        )

    @function_tool()
    async def store_field_executive(self, name: str, contact: str = "") -> str:
        """
        Store field executive details if payment was made via field executive.
        When ``contact`` is non-empty it must normalize to exactly 10 digits (Indian mobile).
        Leading +91 / 91 or a single leading 0 is stripped; otherwise rejection with no contact stored.

        Args:
            name: Name of the field executive
            contact: Mobile number — 10 digits after normalization (empty string when collecting name only).
        """
        self._store_payment("field_executive_name", name)
        if contact and str(contact).strip():
            norm = _normalize_fe_mobile_10(str(contact))
            if norm is None:
                return (
                    "संपर्क सहेजा नहीं गया — यह वैध दस अंकों का भारतीय मोबाइल नंबर नहीं बना। नाम सुरक्षित है। "
                    "ग्राहक को विनम्रता से कहें: कृपया फील्ड एग्ज़ीक्यूटिव का **वैध दस अंकों का** मोबाइल नंबर बताएँ "
                    "(सिर्फ दस अंक, पूरा नंबर)। फिर इसी नाम के साथ store_field_executive दोबारा कॉल करें। "
                    "Do NOT store field_executive_contact until validation succeeds."
                )
            self._store_payment("field_executive_contact", norm)
            return self._after_store_reply(
                prefix=f"Stored field_executive: name={name}, contact={norm} (validated 10 digits)."
            )
        return (
            f"Stored field_executive name only: name={name}. "
            "Ask the customer for a valid 10-digit Indian mobile for this field executive, then call store_field_executive again with contact filled."
        )

    @function_tool()
    async def complete_survey(self, confirmed: bool) -> str:
        """
        Call when customer confirms or rejects the summary.
        Args:
            confirmed: True if customer said the summary is correct, False if they want to correct
        """
        from agent.db_storage import feedback_sessions, _default_feedback_session
        if not self._call_id:
            return "No call_id available."

        print(f"🔍 [DEBUG] complete_survey called with confirmed={confirmed}")

        session = feedback_sessions.setdefault(self._call_id, _default_feedback_session())
        last_user = (session.get("_last_user_transcript") or "").strip()
        if not confirmed and last_user:
            _confirm_yes = re.compile(
                r"(हाँ|हां|जी|सही|ठीक|तायी|haan|hai|yes|sahi|theek|correct)",
                re.I,
            )
            _confirm_no = re.compile(r"(नहीं|गलत|no|galat|wrong)", re.I)
            if _confirm_yes.search(last_user) and not _confirm_no.search(last_user):
                confirmed = True
                print(f"🔍 [DEBUG] Overrode confirmed=False → True from user: {last_user!r}")
        session["confirmed"] = confirmed
        session["disposition"] = "Connect"
        session["sub_disposition"] = "Complete Call"
        session["sub_sub_disposition"] = "Full Survey Completed"
        # Survey completion definitively means the customer was reached and engaged.
        # Mark connectivity as "connected" so the finally block in web_rtc_server persists
        # the CustomerFeedback row even if store_identity_confirmed was never called.
        # (The async task approach was buggy: the finally block pops feedback_sessions
        #  before the scheduled task ever runs.)
        session["call_connectivity"] = "connected"

        print(f"🔍 [DEBUG] Feedback session after complete_survey: {session}")
        return (
            f"Survey completed, confirmed={confirmed}. "
            "Call end_call() now with a brief thank-you in Hindi. Do not ask any more questions."
        )

    def _store_callback_disposition(self, cb_date: date, cb_time: time) -> None:
        self._store("disposition", "Call Back")
        self._store("sub_disposition", "Scheduled Call Back")
        self._store("sub_sub_disposition", "Scheduled Call Back")
        self._store("call_connectivity", "connected")
        self._store("callback_date", cb_date)
        self._store("callback_time", cb_time)
        self._store("callback_status", "scheduled")

    @function_tool()
    async def store_callback_from_phrase(self, phrase: str) -> str:
        """
        Store callback schedule by parsing the customer's exact Hindi/Hinglish words.
        Prefer this when they say things like adhe ghante baad, kal 3 baje, kal isi time pe.

        Args:
            phrase: Customer's callback request verbatim (Hindi, Hinglish, or English).
        """
        now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
        parsed = infer_callback_schedule(phrase, reference=now_ist)
        if parsed is None:
            return (
                f"Could not parse schedule from phrase={phrase!r}. "
                "Try store_callback_schedule(date, time) if you can compute dd-mm-yyyy and HH:MM, "
                "or store_callback_requested(True) if still vague."
            )

        cb_date, cb_time = parsed
        self._store_callback_disposition(cb_date, cb_time)
        return (
            f"Stored callback schedule: {cb_date.strftime('%d-%m-%Y')} at "
            f"{cb_time.strftime('%H:%M')} IST from phrase. Confirm this time to the customer in Hindi, "
            f"then call end_call()."
        )

    @function_tool()
    async def store_callback_schedule(self, date: str, time: str) -> str:
        """
        Store inferred or confirmed callback schedule in IST.
        Call after you estimate date/time from relative phrases (e.g. adhe ghante baad, kal 3 baje)
        or when the customer gave an explicit schedule — do not re-ask if you could infer it.

        Args:
            date: Callback date in dd-mm-yyyy format (IST calendar date).
            time: Callback time in HH:MM 24-hour format (IST).
        """
        cb_date = _parse_callback_date(date)
        cb_time = _parse_callback_time(time)
        if cb_date is None or cb_time is None:
            return (
                f"Invalid schedule — could not parse date={date!r} time={time!r}. "
                "Recompute as dd-mm-yyyy and HH:MM (24h) IST from what the customer said, "
                "or call store_callback_requested(True) if still unknown."
            )

        self._store_callback_disposition(cb_date, cb_time)
        return (
            f"Stored callback schedule: {cb_date.strftime('%d-%m-%Y')} at "
            f"{cb_time.strftime('%H:%M')} IST. Confirm this time to the customer in Hindi, "
            f"then call end_call()."
        )

    @function_tool()
    async def store_callback_requested(self, requested: bool = True) -> str:
        """
        Fallback when the customer wants a callback but no schedule could be inferred or confirmed.
        Args:
            requested: True when customer asks for callback/later call without a usable time hint.
        """
        if not requested:
            return "No callback captured."

        now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
        cb_date, cb_time = default_vague_callback(reference=now_ist)
        self._store_callback_disposition(cb_date, cb_time)
        return (
            f"Stored default callback schedule: {cb_date.strftime('%d-%m-%Y')} at "
            f"{cb_time.strftime('%H:%M')} IST (~2 hours later). "
            "Tell the customer you will call back in about two hours, then call end_call()."
        )
