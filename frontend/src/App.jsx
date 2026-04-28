import React, { useCallback, useEffect, useMemo, useState } from "react";
import { api, formatRupees, uuidv4 } from "./api.js";

function StatusBadge({ status }) {
  const styles = {
    pending: "bg-amber-100 text-amber-800 border-amber-200",
    processing: "bg-blue-100 text-blue-800 border-blue-200",
    completed: "bg-emerald-100 text-emerald-800 border-emerald-200",
    failed: "bg-rose-100 text-rose-800 border-rose-200",
  };
  return (
    <span
      className={`inline-block rounded border px-2 py-0.5 text-xs font-medium ${
        styles[status] || "bg-neutral-100 text-neutral-700 border-neutral-200"
      }`}
    >
      {status}
    </span>
  );
}

function App() {
  const [merchants, setMerchants] = useState([]);
  const [merchantId, setMerchantId] = useState(
    () => localStorage.getItem("playto.merchantId") || ""
  );
  const [me, setMe] = useState(null);
  const [payouts, setPayouts] = useState([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  // Form state
  const [amountRupees, setAmountRupees] = useState("");
  const [bankAccountId, setBankAccountId] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [submitMessage, setSubmitMessage] = useState(null);

  // Load merchants once.
  useEffect(() => {
    api
      .listMerchants()
      .then((list) => {
        setMerchants(list);
        if (!merchantId && list.length > 0) {
          setMerchantId(list[0].id);
        }
      })
      .catch((e) => setError(`Could not load merchants: ${e.message}`));
  }, []);

  // Persist selected merchant.
  useEffect(() => {
    if (merchantId) localStorage.setItem("playto.merchantId", merchantId);
  }, [merchantId]);

  const refresh = useCallback(async () => {
    if (!merchantId) return;
    setLoading(true);
    try {
      // Drive the payout lifecycle. In production (Render), Celery beat does
      // this on a fixed schedule and this call is a harmless no-op.
      await api.tick().catch(() => {});

      const [meData, payoutList] = await Promise.all([
        api.getMe(merchantId),
        api.listPayouts(merchantId),
      ]);
      setMe(meData);
      setPayouts(payoutList);
      if (meData.bank_accounts.length > 0 && !bankAccountId) {
        setBankAccountId(meData.bank_accounts[0].id);
      }
      setError("");
    } catch (e) {
      setError(`Failed to refresh: ${e.message}`);
    } finally {
      setLoading(false);
    }
  }, [merchantId, bankAccountId]);

  // Refresh on merchant change and poll every 3s for live status updates.
  useEffect(() => {
    setMe(null);
    setPayouts([]);
    setBankAccountId("");
  }, [merchantId]);

  useEffect(() => {
    if (!merchantId) return;
    refresh();
    const id = setInterval(refresh, 3000);
    return () => clearInterval(id);
  }, [merchantId, refresh]);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setSubmitMessage(null);
    if (!amountRupees || !bankAccountId) return;

    const amountPaise = Math.round(parseFloat(amountRupees) * 100);
    if (!Number.isFinite(amountPaise) || amountPaise <= 0) {
      setSubmitMessage({ kind: "error", text: "Enter a valid positive amount." });
      return;
    }

    const idempotencyKey = uuidv4();
    setSubmitting(true);
    try {
      const { data, replayed } = await api.createPayout(
        merchantId,
        { amount_paise: amountPaise, bank_account_id: bankAccountId },
        idempotencyKey
      );
      setSubmitMessage({
        kind: "success",
        text: replayed
          ? `Replayed existing payout ${data.id.slice(0, 8)}…`
          : `Created payout ${data.id.slice(0, 8)}…`,
      });
      setAmountRupees("");
      refresh();
    } catch (err) {
      const msg = err.data?.error
        ? `${err.data.error}: ${
            err.data.detail || err.data.available_paise
              ? `available ${formatRupees(err.data.available_paise || 0)}`
              : err.message
          }`
        : err.message;
      setSubmitMessage({ kind: "error", text: msg });
    } finally {
      setSubmitting(false);
    }
  };

  const recentEntries = me?.recent_ledger_entries || [];

  return (
    <div className="min-h-full bg-neutral-50 text-neutral-900">
      <header className="border-b border-neutral-200 bg-white">
        <div className="mx-auto flex max-w-6xl items-center justify-between px-6 py-4">
          <div className="flex items-baseline gap-3">
            <h1 className="text-xl font-semibold tracking-tight">Playto Payouts</h1>
            <span className="text-xs text-neutral-500">demo dashboard</span>
          </div>
          <div className="flex items-center gap-2">
            <label className="text-sm text-neutral-600">Merchant:</label>
            <select
              className="rounded border border-neutral-300 bg-white px-2 py-1 text-sm"
              value={merchantId}
              onChange={(e) => setMerchantId(e.target.value)}
            >
              <option value="">— select —</option>
              {merchants.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.name}
                </option>
              ))}
            </select>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-6xl px-6 py-8">
        {error && (
          <div className="mb-4 rounded border border-rose-200 bg-rose-50 px-4 py-2 text-sm text-rose-800">
            {error}
          </div>
        )}

        {!merchantId && (
          <div className="rounded border border-neutral-200 bg-white p-8 text-center text-neutral-600">
            Pick a merchant above to view their dashboard.
          </div>
        )}

        {merchantId && me && (
          <>
            <section className="grid grid-cols-1 gap-4 md:grid-cols-3">
              <div className="rounded-lg border border-neutral-200 bg-white p-5">
                <div className="text-xs uppercase tracking-wider text-neutral-500">
                  Available balance
                </div>
                <div className="mt-1 text-3xl font-semibold tabular-nums">
                  {formatRupees(me.available_paise)}
                </div>
                <div className="mt-1 text-xs text-neutral-500">
                  Spendable on new payouts.
                </div>
              </div>
              <div className="rounded-lg border border-neutral-200 bg-white p-5">
                <div className="text-xs uppercase tracking-wider text-neutral-500">
                  Held (in flight)
                </div>
                <div className="mt-1 text-3xl font-semibold tabular-nums">
                  {formatRupees(me.held_paise)}
                </div>
                <div className="mt-1 text-xs text-neutral-500">
                  Pending or processing payouts.
                </div>
              </div>
              <div className="rounded-lg border border-neutral-200 bg-white p-5">
                <div className="text-xs uppercase tracking-wider text-neutral-500">
                  Status
                </div>
                <div className="mt-1 text-sm">
                  <div>{me.bank_accounts.length} bank account(s)</div>
                  <div className="text-neutral-500">
                    {loading ? "refreshing…" : "live (polls every 3s)"}
                  </div>
                </div>
              </div>
            </section>

            <section className="mt-8 grid grid-cols-1 gap-6 lg:grid-cols-2">
              <div className="rounded-lg border border-neutral-200 bg-white">
                <div className="border-b border-neutral-200 px-5 py-3 text-sm font-semibold">
                  Request a payout
                </div>
                <form onSubmit={handleSubmit} className="space-y-4 p-5">
                  <div>
                    <label className="mb-1 block text-xs font-medium text-neutral-700">
                      Amount (₹)
                    </label>
                    <input
                      type="number"
                      step="0.01"
                      min="0.01"
                      value={amountRupees}
                      onChange={(e) => setAmountRupees(e.target.value)}
                      className="w-full rounded border border-neutral-300 px-3 py-2 text-sm tabular-nums focus:border-neutral-900 focus:outline-none"
                      placeholder="e.g. 1500.00"
                      required
                    />
                  </div>
                  <div>
                    <label className="mb-1 block text-xs font-medium text-neutral-700">
                      Bank account
                    </label>
                    <select
                      value={bankAccountId}
                      onChange={(e) => setBankAccountId(e.target.value)}
                      className="w-full rounded border border-neutral-300 bg-white px-3 py-2 text-sm"
                      required
                    >
                      {me.bank_accounts.map((b) => (
                        <option key={b.id} value={b.id}>
                          {b.account_holder_name} · {b.account_number_masked} · {b.ifsc}
                        </option>
                      ))}
                    </select>
                  </div>
                  <button
                    type="submit"
                    disabled={submitting}
                    className="rounded bg-neutral-900 px-4 py-2 text-sm font-medium text-white hover:bg-neutral-800 disabled:opacity-50"
                  >
                    {submitting ? "Submitting…" : "Request payout"}
                  </button>
                  {submitMessage && (
                    <div
                      className={`text-sm ${
                        submitMessage.kind === "error"
                          ? "text-rose-700"
                          : "text-emerald-700"
                      }`}
                    >
                      {submitMessage.text}
                    </div>
                  )}
                  <div className="text-xs text-neutral-500">
                    A fresh idempotency key is generated for every form submission.
                    Re-submitting with the same key would return the same payout
                    rather than creating a duplicate.
                  </div>
                </form>
              </div>

              <div className="rounded-lg border border-neutral-200 bg-white">
                <div className="border-b border-neutral-200 px-5 py-3 text-sm font-semibold">
                  Recent ledger entries
                </div>
                <ul className="divide-y divide-neutral-100">
                  {recentEntries.length === 0 && (
                    <li className="px-5 py-4 text-sm text-neutral-500">No entries yet.</li>
                  )}
                  {recentEntries.map((e) => (
                    <li key={e.id} className="flex items-center justify-between px-5 py-3 text-sm">
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-neutral-900">{e.description}</div>
                        <div className="text-xs text-neutral-500">
                          {new Date(e.created_at).toLocaleString()}
                        </div>
                      </div>
                      <div
                        className={`ml-4 tabular-nums ${
                          e.entry_type === "credit" ? "text-emerald-700" : "text-rose-700"
                        }`}
                      >
                        {e.entry_type === "credit" ? "+" : "−"}
                        {formatRupees(e.amount_paise)}
                      </div>
                    </li>
                  ))}
                </ul>
              </div>
            </section>

            <section className="mt-8 rounded-lg border border-neutral-200 bg-white">
              <div className="border-b border-neutral-200 px-5 py-3 text-sm font-semibold">
                Payout history
              </div>
              <div className="overflow-x-auto">
                <table className="min-w-full text-sm">
                  <thead className="bg-neutral-50 text-left text-xs uppercase tracking-wider text-neutral-500">
                    <tr>
                      <th className="px-5 py-2 font-medium">When</th>
                      <th className="px-5 py-2 font-medium">Amount</th>
                      <th className="px-5 py-2 font-medium">Status</th>
                      <th className="px-5 py-2 font-medium">Attempts</th>
                      <th className="px-5 py-2 font-medium">Bank</th>
                      <th className="px-5 py-2 font-medium">ID</th>
                    </tr>
                  </thead>
                  <tbody>
                    {payouts.length === 0 && (
                      <tr>
                        <td colSpan={6} className="px-5 py-6 text-center text-neutral-500">
                          No payouts yet. Submit one above to see it move through the
                          state machine.
                        </td>
                      </tr>
                    )}
                    {payouts.map((p) => (
                      <tr key={p.id} className="border-t border-neutral-100">
                        <td className="whitespace-nowrap px-5 py-2 text-neutral-700">
                          {new Date(p.created_at).toLocaleString()}
                        </td>
                        <td className="px-5 py-2 tabular-nums">
                          {formatRupees(p.amount_paise)}
                        </td>
                        <td className="px-5 py-2">
                          <StatusBadge status={p.status} />
                          {p.failure_reason && (
                            <div className="mt-1 text-xs text-rose-700">{p.failure_reason}</div>
                          )}
                        </td>
                        <td className="px-5 py-2 tabular-nums">{p.attempts}</td>
                        <td className="px-5 py-2 text-neutral-600">
                          {p.bank_account?.account_number_masked}
                        </td>
                        <td className="px-5 py-2 font-mono text-xs text-neutral-500">
                          {p.id.slice(0, 8)}…
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          </>
        )}
      </main>

      <footer className="border-t border-neutral-200 bg-white py-4 text-center text-xs text-neutral-500">
        Playto payout engine — demo build. All amounts stored as paise (BigInteger).
      </footer>
    </div>
  );
}

export default App;
