import { useCallback, useEffect, useState } from 'react';

const STATUS_STYLES = {
  scheduled: 'bg-blue-50 text-blue-700 border-blue-100',
  due: 'bg-amber-50 text-amber-700 border-amber-200 animate-pulse',
  dialing: 'bg-purple-50 text-purple-700 border-purple-200 animate-pulse',
  completed: 'bg-emerald-50 text-emerald-700 border-emerald-100',
  missed: 'bg-slate-100 text-slate-600 border-slate-200',
  cancelled: 'bg-gray-50 text-gray-500 border-gray-200',
};

const FILTERS = ['scheduled', 'due', 'completed', 'missed', 'cancelled', 'All'];

function formatScheduled(row) {
  if (!row.callback_date || !row.callback_time) return '—';
  const [y, m, d] = row.callback_date.split('-');
  return `${d}-${m}-${y} ${row.callback_time}`;
}

export default function CallbackQueue({ API_BASE }) {
  const [callbacks, setCallbacks] = useState([]);
  const [filter, setFilter] = useState('scheduled');
  const [loading, setLoading] = useState(false);
  const [scheduler, setScheduler] = useState(null);
  const [actionId, setActionId] = useState(null);

  const fetchCallbacks = useCallback(async () => {
    setLoading(true);
    try {
      const params = new URLSearchParams();
      if (filter === 'due') {
        params.set('due_only', 'true');
        params.set('status', 'scheduled');
      } else {
        params.set('status', filter);
      }

      const [listRes, schedRes] = await Promise.all([
        fetch(`${API_BASE}/callbacks?${params.toString()}`),
        fetch(`${API_BASE}/callbacks/scheduler/status`),
      ]);

      if (listRes.ok) {
        setCallbacks(await listRes.json());
      }
      if (schedRes.ok) {
        setScheduler(await schedRes.json());
      }
    } catch (error) {
      console.error('Failed to load callbacks', error);
    } finally {
      setLoading(false);
    }
  }, [API_BASE, filter]);

  useEffect(() => {
    fetchCallbacks();
    const timer = setInterval(fetchCallbacks, 30000);
    return () => clearInterval(timer);
  }, [fetchCallbacks]);

  const handleDial = async (id) => {
    setActionId(id);
    try {
      const res = await fetch(`${API_BASE}/callbacks/${id}/dial`, { method: 'POST' });
      const data = await res.json();
      if (!res.ok) {
        alert(data.detail || 'Dial failed');
      }
      await fetchCallbacks();
    } catch (error) {
      alert('Dial failed');
    } finally {
      setActionId(null);
    }
  };

  const handleCancel = async (id) => {
    if (!window.confirm('Cancel this scheduled callback?')) return;
    setActionId(id);
    try {
      const res = await fetch(`${API_BASE}/callbacks/${id}/cancel`, { method: 'POST' });
      const data = await res.json();
      if (!res.ok) {
        alert(data.detail || 'Cancel failed');
      }
      await fetchCallbacks();
    } catch (error) {
      alert('Cancel failed');
    } finally {
      setActionId(null);
    }
  };

  return (
    <div className="flex flex-col h-full rounded-2xl border border-gray-200 bg-white shadow-sm overflow-hidden">
      <div className="px-6 py-4 border-b border-gray-100 flex items-center justify-between shrink-0">
        <div>
          <h3 className="font-bold text-gray-900">Callback Queue</h3>
          <p className="text-xs text-gray-500 mt-0.5">
            {scheduler?.enabled
              ? 'Auto-dialer scheduler is running'
              : 'Scheduler disabled via ENABLE_CALLBACK_SCHEDULER'}
          </p>
        </div>
        <button
          onClick={fetchCallbacks}
          disabled={loading}
          className="text-xs font-semibold text-gray-600 hover:text-gray-900 border border-gray-200 rounded-xl px-3 py-1.5 bg-white"
        >
          {loading ? 'Refreshing…' : 'Refresh'}
        </button>
      </div>

      <div className="px-6 py-3 border-b border-gray-50 flex gap-2 flex-wrap shrink-0">
        {FILTERS.map((item) => (
          <button
            key={item}
            onClick={() => setFilter(item)}
            className={`px-3 py-1 rounded-full text-[11px] font-bold uppercase tracking-wide border transition ${
              filter === item
                ? 'bg-gray-900 text-white border-gray-900'
                : 'bg-white text-gray-500 border-gray-200 hover:border-gray-400'
            }`}
          >
            {item}
          </button>
        ))}
      </div>

      <div className="flex-1 overflow-auto scrollbar-thin">
        <table className="w-full text-left text-sm">
          <thead className="sticky top-0 bg-white/95 backdrop-blur-sm z-10">
            <tr>
              <th className="p-4 border-b border-gray-100 text-[11px] uppercase tracking-widest text-gray-400 font-bold">Customer</th>
              <th className="p-4 border-b border-gray-100 text-[11px] uppercase tracking-widest text-gray-400 font-bold">Phone</th>
              <th className="p-4 border-b border-gray-100 text-[11px] uppercase tracking-widest text-gray-400 font-bold">Scheduled (IST)</th>
              <th className="p-4 border-b border-gray-100 text-[11px] uppercase tracking-widest text-gray-400 font-bold">Status</th>
              <th className="p-4 border-b border-gray-100 text-[11px] uppercase tracking-widest text-gray-400 font-bold text-right">Actions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-50">
            {callbacks.map((row) => {
              const statusKey = row.is_due && row.callback_status === 'scheduled' ? 'due' : row.callback_status;
              const statusCls = STATUS_STYLES[statusKey] || STATUS_STYLES.scheduled;
              const busy = actionId === row.id;
              return (
                <tr key={row.id} className="hover:bg-gray-50/80">
                  <td className="p-4">
                    <div className="font-semibold text-gray-900">{row.customer_name || '—'}</div>
                    <div className="text-[11px] text-gray-400 font-mono">{row.agreement_no || '—'}</div>
                  </td>
                  <td className="p-4 text-gray-500 tabular-nums">{row.customer_phone || '—'}</td>
                  <td className="p-4 text-gray-700 font-medium">{formatScheduled(row)}</td>
                  <td className="p-4">
                    <span className={`px-2.5 py-1 rounded-full text-[10px] font-bold border uppercase tracking-wider ${statusCls}`}>
                      {row.is_due && row.callback_status === 'scheduled' ? 'Due' : row.callback_status}
                    </span>
                  </td>
                  <td className="p-4 text-right space-x-2">
                    {row.callback_status === 'scheduled' && (
                      <>
                        <button
                          onClick={() => handleDial(row.id)}
                          disabled={busy}
                          className="text-[11px] font-bold uppercase tracking-wide px-3 py-1.5 rounded-lg bg-gray-900 text-white hover:bg-gray-800 disabled:opacity-50"
                        >
                          {busy ? '…' : 'Dial Now'}
                        </button>
                        <button
                          onClick={() => handleCancel(row.id)}
                          disabled={busy}
                          className="text-[11px] font-bold uppercase tracking-wide px-3 py-1.5 rounded-lg border border-gray-200 text-gray-600 hover:border-gray-400 disabled:opacity-50"
                        >
                          Cancel
                        </button>
                      </>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>

        {callbacks.length === 0 && !loading && (
          <div className="flex flex-col items-center justify-center py-20 text-gray-400">
            <p className="text-xs font-bold uppercase tracking-widest">No callbacks in this view</p>
          </div>
        )}
      </div>
    </div>
  );
}
