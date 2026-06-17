import { useState, useEffect } from 'react';
import InitialView from './components/InitialView';
import DashboardLayout from './components/DashboardLayout';

const API_BASE = '/api';

export default function App() {
  const [view, setView] = useState('initial');
  const [customers, setCustomers] = useState([]);
  const [dateRange, setDateRange] = useState({ start: '', end: '' });
  const [filters, setFilters] = useState({
    disposition: 'All',
    callStatus: 'All',
    tableName: 'customer_feedback',
  });
  const [downloading, setDownloading] = useState(false);

  const fetchCustomers = async () => {
    try {
      const response = await fetch(`${API_BASE}/customers`);
      if (!response.ok) {
        throw new Error(`Failed to load customers (${response.status})`);
      }
      const data = await response.json();
      setCustomers(data.map(c => ({ ...c, status: c.call_status || 'pending' })));
      return data;
    } catch (error) {
      console.error('Failed to fetch customers', error);
      return [];
    }
  };

  useEffect(() => {
    fetchCustomers().then(data => {
      if (data && data.length > 0) {
        setView('dashboard');
      }
    });
  }, []);

  const handleUpload = async (file) => {
    const formData = new FormData();
    formData.append('file', file);

    const response = await fetch(`${API_BASE}/customers/upload`, {
      method: 'POST',
      body: formData,
    });
    const result = await response.json();
    if (!response.ok || !result.success) {
      throw new Error(result.detail || 'Upload failed');
    }
    await fetchCustomers();
    setView('dashboard');
  };

  const handleDownload = async () => {
    const params = new URLSearchParams({
      table: filters.tableName,
      disposition: filters.disposition,
      call_status: filters.callStatus,
    });
    if (dateRange.start) params.set('start', dateRange.start);
    if (dateRange.end) params.set('end', dateRange.end);

    setDownloading(true);
    try {
      const response = await fetch(`${API_BASE}/customers/download?${params.toString()}`);
      if (!response.ok) {
        let message = `Export failed (${response.status})`;
        try {
          const err = await response.json();
          message = err.detail || message;
        } catch (_) {
          // ignore non-JSON error bodies
        }
        throw new Error(message);
      }

      const blob = await response.blob();
      const dispositionHeader = response.headers.get('Content-Disposition') || '';
      const match = dispositionHeader.match(/filename="?([^";\n]+)"?/i);
      const filename = match?.[1] || `${filters.tableName}_export.xlsx`;

      const url = window.URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(url);
    } catch (error) {
      alert(error.message || 'Download failed. Check backend connection.');
    } finally {
      setDownloading(false);
    }
  };

  const handleReset = () => {
    setView('initial');
    setCustomers([]);
  };

  return (
    <div className="min-h-screen bg-gray-50">
      {view === 'initial' ? (
        <InitialView
          dateRange={dateRange}
          setDateRange={setDateRange}
          filters={filters}
          setFilters={setFilters}
          onUpload={handleUpload}
          onDownload={handleDownload}
          downloading={downloading}
        />
      ) : (
        <DashboardLayout
          customers={customers}
          setCustomers={setCustomers}
          dateRange={dateRange}
          setDateRange={setDateRange}
          filters={filters}
          setFilters={setFilters}
          onDownload={handleDownload}
          downloading={downloading}
          onReset={handleReset}
          API_BASE={API_BASE}
        />
      )}
    </div>
  );
}
