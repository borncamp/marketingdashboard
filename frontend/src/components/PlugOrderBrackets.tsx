import { useState, useEffect } from 'react';
import { ordersApi } from '../services/api';

interface BracketData {
  "4_or_less": number;
  "5_to_10": number;
  "11_to_20": number;
  "21_to_40": number;
  over_40: number;
  total: number;
}

const BRACKETS: { key: keyof Omit<BracketData, 'total'>; label: string; color: string }[] = [
  { key: "4_or_less", label: "4 or fewer",  color: "blue"    },
  { key: "5_to_10",   label: "5 – 10",      color: "teal"    },
  { key: "11_to_20",  label: "11 – 20",     color: "green"   },
  { key: "21_to_40",  label: "21 – 40",     color: "emerald" },
  { key: "over_40",   label: "40+",          color: "purple"  },
];

const COLOR_CLASSES: Record<string, { card: string; label: string; value: string; sub: string; bar: string }> = {
  blue:    { card: "bg-blue-50 border-blue-200",    label: "text-blue-500",   value: "text-blue-700",   sub: "text-blue-400",   bar: "bg-blue-400"    },
  teal:    { card: "bg-teal-50 border-teal-200",    label: "text-teal-500",   value: "text-teal-700",   sub: "text-teal-400",   bar: "bg-teal-400"    },
  green:   { card: "bg-green-50 border-green-200",  label: "text-green-500",  value: "text-green-700",  sub: "text-green-400",  bar: "bg-green-400"   },
  emerald: { card: "bg-emerald-50 border-emerald-200", label: "text-emerald-500", value: "text-emerald-700", sub: "text-emerald-400", bar: "bg-emerald-400" },
  purple:  { card: "bg-purple-50 border-purple-200", label: "text-purple-500", value: "text-purple-700", sub: "text-purple-400", bar: "bg-purple-400"  },
};

const getDefaultStartDate = () => {
  const d = new Date();
  d.setFullYear(d.getFullYear() - 1);
  return d.toISOString().split('T')[0];
};

export default function PlugOrderBrackets() {
  const [startDate, setStartDate] = useState(getDefaultStartDate);
  const [data, setData] = useState<BracketData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    loadData();
  }, [startDate]);

  const loadData = async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await ordersApi.getPlugOrderBrackets(startDate);
      setData(result);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load bracket data');
    } finally {
      setLoading(false);
    }
  };

  const getPct = (count: number) =>
    data && data.total > 0 ? Math.round((count / data.total) * 100) : 0;

  return (
    <div className="max-w-4xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
      {/* Date picker */}
      <div className="flex items-center gap-3 mb-8">
        <label className="text-sm font-medium text-gray-700">Since:</label>
        <input
          type="date"
          value={startDate}
          onChange={e => setStartDate(e.target.value)}
          className="border border-gray-300 rounded px-3 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-teal-400"
        />
        {loading && <span className="text-sm text-gray-400">Loading...</span>}
      </div>

      {error && (
        <div className="bg-red-50 border border-red-200 rounded-lg p-4 mb-6 text-red-700 text-sm">
          {error}
        </div>
      )}

      {data && data.total === 0 && !loading && (
        <div className="bg-yellow-50 border border-yellow-200 rounded-lg p-4 mb-6 text-yellow-700 text-sm">
          No orders containing 2&quot; Plug items found since {startDate}.
        </div>
      )}

      {data && data.total > 0 && (
        <>
          {/* Summary cards */}
          <div className="flex flex-wrap gap-3 mb-8">
            {BRACKETS.map(bracket => {
              const count = data[bracket.key];
              const pct = getPct(count);
              const c = COLOR_CLASSES[bracket.color];
              return (
                <div key={bracket.key} className={`border rounded-lg px-4 py-3 min-w-[120px] ${c.card}`}>
                  <div className={`text-xs uppercase font-medium mb-1 ${c.label}`}>{bracket.label}</div>
                  <div className={`text-2xl font-bold ${c.value}`}>{count.toLocaleString()}</div>
                  <div className={`text-sm ${c.sub}`}>{pct}% of orders</div>
                </div>
              );
            })}
          </div>

          {/* Table */}
          <div className="bg-white rounded-lg shadow-md overflow-hidden">
            <table className="w-full text-sm">
              <thead className="bg-gray-50 border-b border-gray-200">
                <tr>
                  <th className="text-left px-4 py-3 font-semibold text-gray-700">Bracket</th>
                  <th className="text-right px-4 py-3 font-semibold text-gray-700">Orders</th>
                  <th className="text-right px-4 py-3 font-semibold text-gray-700 w-20">%</th>
                  <th className="px-4 py-3 w-48"></th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-100">
                {BRACKETS.map(bracket => {
                  const count = data[bracket.key];
                  const pct = getPct(count);
                  const c = COLOR_CLASSES[bracket.color];
                  return (
                    <tr key={bracket.key} className="hover:bg-gray-50">
                      <td className="px-4 py-3 font-medium text-gray-800">{bracket.label} plants</td>
                      <td className="px-4 py-3 text-right text-gray-700">{count.toLocaleString()}</td>
                      <td className="px-4 py-3 text-right text-gray-500">{pct}%</td>
                      <td className="px-4 py-3">
                        <div className="bg-gray-100 rounded h-3 w-full">
                          <div className={`h-3 rounded ${c.bar}`} style={{ width: `${pct}%` }} />
                        </div>
                      </td>
                    </tr>
                  );
                })}
                <tr className="bg-gray-50 border-t-2 border-gray-200 font-semibold">
                  <td className="px-4 py-3 text-gray-800">Total plug orders</td>
                  <td className="px-4 py-3 text-right text-gray-800">{data.total.toLocaleString()}</td>
                  <td className="px-4 py-3 text-right text-gray-500">100%</td>
                  <td />
                </tr>
              </tbody>
            </table>
          </div>
        </>
      )}
    </div>
  );
}
