import { useState, useRef, useEffect } from 'react'
import LiveOutput from '../components/LiveOutput.jsx'
import { useRunState } from '../hooks/useRunState.js'
import { addHistory, getLgimDeals, getLgimRunStatus, getLgimStatuses, lookupLgimDeal } from '../api.js'

// spec §22.9. The 13 statuses, their order and the §22.2 warning rule all come from
// the backend (GET /statuses, and the transition_warnings on /deals and /lookup).
// They are never written out here. These three lists mirror lgim_engine's pins. A
// value the engine doesn't know warns and draws, so a drift here can't break a run.
const CURRENCIES = ['USD', 'GBP', 'EUR']                     // lgim_engine.CCY_CONVENTIONS
const COUPON_TYPES = ['Fixed', 'Float', 'Mixed']   // lgim_engine.COUPON_TYPES — no Prelim (§22.7)
const REGISTRATION_TYPES = ['144A', 'Reg S', '144A/Reg S']   // lgim_engine.REGISTRATION_TYPES

const LS_KEY = 'pbi.lgim'
function lsRead() { try { return JSON.parse(localStorage.getItem(LS_KEY)) || {} } catch { return {} } }

const sleep = ms => new Promise(r => setTimeout(r, ms))

export default function LgimTab({ config, activeEnvName, prefill, onPrefillConsumed }) {
  const defaults = config?.tool_defaults?.lgim || {}
  // A history re-run carries one action's params. Prefill only that panel (§13.5).
  const pf = prefill || {}
  const pfUpd = pf.action === 'update' ? pf : {}
  const pfIns = pf.action === 'update' ? {} : pf
  const ls = lsRead()

  // ── Insert form ──
  const [tranches, setTranches] = useState(pfIns.tranches ?? ls.tranches ?? defaults.tranches ?? 2)
  const [status, setStatus] = useState(pfIns.status ?? ls.status ?? defaults.status ?? '')
  const [currency, setCurrency] = useState(pfIns.currency ?? ls.currency ?? defaults.currency ?? '')
  // A Prelim saved before S7 (localStorage, a history re-run) falls back to random.
  const [couponType, setCouponType] = useState(() => {
    const saved = pfIns.coupon_type ?? ls.coupon_type ?? defaults.coupon_type ?? ''
    return COUPON_TYPES.includes(saved) ? saved : ''
  })
  const [registration, setRegistration] = useState(
    pfIns.registration_type ?? ls.registration_type ?? defaults.registration_type ?? '')
  const [insertDry, setInsertDry] = useState(pfIns.dry_run ?? ls.insert_dry_run ?? false)

  // ── Update form ──
  const [storeId, setStoreId] = useState(pfUpd.store_id ?? ls.store_id ?? '')
  const [target, setTarget] = useState(pfUpd.target_status ?? ls.target_status ?? '')
  const [updateDry, setUpdateDry] = useState(pfUpd.dry_run ?? ls.update_dry_run ?? false)

  useEffect(() => { if (prefill) onPrefillConsumed?.() }, []) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    try {
      localStorage.setItem(LS_KEY, JSON.stringify({
        tranches, status, currency, coupon_type: couponType, registration_type: registration,
        insert_dry_run: insertDry, store_id: storeId, target_status: target,
        update_dry_run: updateDry,
      }))
    } catch {}
  }, [tranches, status, currency, couponType, registration, insertDry, storeId, target, updateDry])

  const envRef = useRef(activeEnvName)
  envRef.current = activeEnvName

  // ── The status table (§22.2), served by the backend ──
  const [statuses, setStatuses] = useState([])     // [{status, position, stage, ...}]
  const [statusError, setStatusError] = useState(null)
  useEffect(() => {
    getLgimStatuses()
      .then(r => setStatuses(r.statuses || []))
      .catch(err => setStatusError(err.message))
  }, [])
  const stageOf = Object.fromEntries(statuses.map(s => [s.status, s.stage]))

  // ── The deal store, for the active environment ──
  const [deals, setDeals] = useState([])
  const [dealsEnv, setDealsEnv] = useState(null)
  const [dealsError, setDealsError] = useState(null)
  const loadSeq = useRef(0)

  // The header's env switch saves the config without waiting, so /deals can still
  // answer for the old environment. Retry briefly until the server agrees.
  async function loadDeals() {
    const seq = ++loadSeq.current
    for (let i = 0; i < 6; i++) {
      let r
      try {
        r = await getLgimDeals()
      } catch (err) {
        if (seq === loadSeq.current) setDealsError(err.message)
        return
      }
      if (seq !== loadSeq.current) return
      if (r.env === envRef.current || i === 5) {
        setDeals(r.deals || [])
        setDealsEnv(r.env)
        setDealsError(null)
        return
      }
      await sleep(300)
    }
  }
  useEffect(() => { loadDeals() }, [activeEnvName]) // eslint-disable-line react-hooks/exhaustive-deps

  const deal = deals.find(d => d.id === storeId) || null
  // Runs go to the server's active environment. If it disagrees with the header,
  // a run would go somewhere other than where the user thinks, so block it.
  const envMismatch = dealsEnv != null && dealsEnv !== activeEnvName

  // ── Lookup: the platform's view of the selected deal (§22.4) ──
  const [lookup, setLookup] = useState(null)
  const [lookupBusy, setLookupBusy] = useState(false)
  const [lookupError, setLookupError] = useState(null)
  const lookupSeq = useRef(0)
  // Picking another deal, switching environment or finishing a run makes any lookup,
  // pending or shown, stale. Bumping the sequence drops a pending one's reply.
  function resetLookup() {
    lookupSeq.current++
    setLookup(null)
    setLookupError(null)
    setLookupBusy(false)
  }
  useEffect(resetLookup, [storeId, activeEnvName])
  const lk = lookup && lookup.store_id === storeId ? lookup : null

  async function runLookup() {
    const seq = ++lookupSeq.current
    setLookupBusy(true)
    setLookupError(null)
    try {
      const r = await lookupLgimDeal(storeId)
      if (seq === lookupSeq.current) setLookup(r)
    } catch (err) {
      if (seq === lookupSeq.current) setLookupError(err.detail || err.message)
    } finally {
      if (seq === lookupSeq.current) setLookupBusy(false)
    }
  }

  // The warning as served: against the platform's view once looked up, else against
  // the store (§22.8, "the later of the two").
  const warnMap = (lk ? lk.transition_warnings : deal?.transition_warnings) || {}
  const warning = target ? warnMap[target] : null

  // ── Runs: insert and update share one run state and one live output ──
  const paramsRef = useRef(null)
  const summaryRef = useRef('')
  const runIdRef = useRef(null)
  // True from a run's finish() until its engine thread has really ended. A stopped
  // run is 'stopping' on the server, which does not count as busy there, so without
  // this a second run could start beside it and both would write the deal store.
  const [draining, setDraining] = useState(false)

  // After Stop, finish() fires as soon as the stop is requested, while the engine may
  // still be recording the tranche it was sending (§22.8). Wait for the run to end
  // (30 s at most; Refresh covers the rest), then re-read the store.
  async function reloadWhenRunEnds(id) {
    setDraining(true)
    for (let i = 0; id && i < 60; i++) {
      try {
        if ((await getLgimRunStatus(id)).status === 'done') break
      } catch { break }
      await sleep(500)
    }
    setDraining(false)
    resetLookup()
    loadDeals()
  }

  function recordRun(core) {
    const p = paramsRef.current
    if (p) {
      addHistory({
        ts: new Date().toISOString(),
        tool: 'lgim',
        env: envRef.current,
        params_summary: summaryRef.current,
        params_raw: p,
        ok: core.ok, fail: core.fail, total: core.total,
        status: core.status, dur_seconds: core.durSeconds,
      }).catch(() => {})
    }
    // The store changed, or may have. Any lookup is now stale.
    resetLookup()
    reloadWhenRunEnds(runIdRef.current)
  }

  const { running, logs, summary, error, runId, status: runStatus, start, stop } =
    useRunState('lgim', recordRun)
  runIdRef.current = runId

  function runInsert() {
    const p = {
      action: 'insert',
      tranches: Number(tranches),
      status, currency, coupon_type: couponType, registration_type: registration,
      dry_run: insertDry,
    }
    paramsRef.current = p
    summaryRef.current = `insert · ${p.tranches} tranches · ${status || 'random status'} · ` +
      `${currency || 'any ccy'} · ${couponType || 'random coupon'} · ` +
      `${registration || 'random reg'}${insertDry ? ' · dry run' : ''}`
    start(p)
  }

  function runUpdate() {
    if (!deal || !target) return
    // A dry-run deal is forced to dry run by the engine (§22.8). Send what it will do.
    const dry = deal.dry_run || updateDry
    const p = { action: 'update', store_id: deal.id, target_status: target, dry_run: dry }
    paramsRef.current = p
    summaryRef.current = `update · ${deal.issuer} (${deal.id}) · ${deal.status} → ${target}` +
      `${warning ? ' · warned' : ''}${dry ? ' · dry run' : ''}`
    start(p)
  }

  const statusOptions = statuses.map(s => (
    <option key={s.status} value={s.status}>{s.status} · stage {s.stage}</option>
  ))

  return (
    <div className="tab-content">
      {/* Left column: the two forms. Right column: the deal's tranches, then live output. */}
      <div className="lgim-col forms">
        {(error || statusError) && (
          <div className="alert alert-error">{error || `Could not load statuses: ${statusError}`}</div>
        )}

        {/* ── Insert ── */}
        <div className="card">
          <div className="card-header">Insert — a new deal</div>
          <div className="card-body">
            <div className="field-row">
              <div className="field">
                <label>Tranches</label>
                <input type="number" min="1" max="30" value={tranches}
                  onChange={e => setTranches(e.target.value)} />
                <div className="field-hint">one POST per tranche · 1–30</div>
              </div>
              <div className="field">
                <label>Starting status</label>
                <select value={status} onChange={e => setStatus(e.target.value)}>
                  <option value="">random</option>
                  {statusOptions}
                </select>
                <div className="field-hint">sent as <code>TRANCHE_STATUS</code> on every tranche</div>
              </div>
            </div>

            <div className="field-row">
              <div className="field">
                <label>Currency</label>
                <select value={currency} onChange={e => setCurrency(e.target.value)}>
                  <option value="">random</option>
                  {CURRENCIES.map(c => <option key={c} value={c}>{c}</option>)}
                </select>
              </div>
              <div className="field">
                <label>Coupon type</label>
                <select value={couponType} onChange={e => setCouponType(e.target.value)}>
                  <option value="">random — Fixed or Float per deal</option>
                  {COUPON_TYPES.map(c => <option key={c} value={c}>{c}</option>)}
                </select>
                <div className="field-hint">Mixed = a Fixed ladder plus one Float twin</div>
              </div>
            </div>

            <div className="field">
              <label>Registration</label>
              <select value={registration} onChange={e => setRegistration(e.target.value)}>
                <option value="">random</option>
                {REGISTRATION_TYPES.map(r => <option key={r} value={r}>{r}</option>)}
              </select>
            </div>

            <div className="toggle-row">
              <label>Dry run — generate only, no POST (stored as a dry-run deal)</label>
              <label className="toggle">
                <input type="checkbox" checked={insertDry}
                  onChange={e => setInsertDry(e.target.checked)} />
                <span className="toggle-slider" />
              </label>
            </div>

            <div className="btn-row">
              <button className="btn btn-primary" disabled={running || draining || envMismatch} onClick={runInsert}>▶ Insert</button>
              <button className="btn btn-danger" disabled={!running} onClick={stop}>■ Stop</button>
            </div>
          </div>
        </div>

        {/* ── Update ── */}
        <div className="card">
          <div className="card-header">Update — a stored deal</div>
          <div className="card-body">
            {dealsError && <div className="alert alert-error">Could not load deals: {dealsError}</div>}
            {envMismatch && (
              <div className="alert alert-warn">
                The server's active environment is “{dealsEnv}”, not “{activeEnvName}”. The
                list shows its deals. Insert and Publish are blocked until the two agree.
                Reload the page if this persists.
              </div>
            )}

            <div className="field">
              <label>Deal</label>
              <div className="lgim-picker">
                <select value={storeId} onChange={e => setStoreId(e.target.value)}>
                  <option value="">
                    {deals.length ? '— pick a deal —' : `no deals stored for ${dealsEnv ?? activeEnvName}`}
                  </option>
                  {deals.map(d => (
                    <option key={d.id} value={d.id}>
                      {d.issuer} · {d.tranches.length} tr · {d.status}{d.mixed ? ' (mixed)' : ''} ·
                      {d.dry_run ? ' dry run' : ' live'} · {d.id}
                    </option>
                  ))}
                </select>
                <button className="btn btn-ghost btn-sm" onClick={loadDeals}>↻ Refresh</button>
              </div>
              <div className="field-hint">
                only deals this tool created in “{activeEnvName}” are listed (§22.3)
              </div>
              {storeId && !deal && deals.length > 0 && (
                <div className="alert alert-warn">
                  Deal {storeId} is not in this environment's store. It may belong to another
                  environment, or have been pruned (only the newest 200 dry-run deals are kept).
                </div>
              )}
            </div>

            {deal && (
              <>
                <div className="field-hint" style={{ marginBottom: 12 }}>
                  {deal.issuer} · {deal.ticker} · created {new Date(deal.created).toLocaleString('en-GB')}
                  {deal.dry_run && <> · <strong>dry-run deal</strong>: never on the platform, so no
                    lookup, and every update is a dry run</>}
                  {deal.mixed && <> · <strong>tranches disagree</strong> (a NACK or Stop part-way)
                    — publishing the target again finishes it</>}
                </div>

                <div className="field">
                  <label>Target status — applies to every tranche</label>
                  <select value={target} onChange={e => setTarget(e.target.value)}>
                    <option value="">— pick a status —</option>
                    {statusOptions}
                  </select>
                </div>
                {warning && (
                  <div className="alert alert-warn">
                    ⚠ {warning}
                    <div className="alert-line">
                      Publishing is still allowed{lk ? ' · judged against the platform view' : ''}.
                    </div>
                  </div>
                )}

                <div className="toggle-row">
                  <label>
                    {deal.dry_run
                      ? 'Dry run — forced on for a dry-run deal'
                      : 'Dry run — preview only, the store is not updated'}
                  </label>
                  <label className="toggle">
                    <input type="checkbox" checked={deal.dry_run || updateDry}
                      disabled={deal.dry_run}
                      onChange={e => setUpdateDry(e.target.checked)} />
                    <span className="toggle-slider" />
                  </label>
                </div>

                <div className="btn-row">
                  <button className="btn btn-primary" disabled={running || draining || !target || envMismatch}
                    onClick={runUpdate}>▶ Publish</button>
                  <button className="btn btn-danger" disabled={!running} onClick={stop}>■ Stop</button>
                </div>
              </>
            )}
          </div>
        </div>
      </div>

      <div className="lgim-col output">
        {deal && (
          <div className="card lgim-tranches">
            <div className="card-header">Tranches — {deal.issuer} · {deal.id}</div>
            <div className="card-body">
              <table className="lgim-table">
                <thead>
                  <tr>
                    <th>Tranche (ISSUANCE_DATA_KEY)</th>
                    <th>Stored status</th>
                    {lk && <><th>Ccy · tenor</th><th>Matched</th><th>Platform deal · book</th>
                      <th>Effective</th></>}
                  </tr>
                </thead>
                <tbody>
                  {deal.tranches.map(t => {
                    const row = lk?.tranches.find(r => r.key === t.key)
                    return (
                      <tr key={t.key}>
                        <td className="mono">{t.key}</td>
                        <td>{t.status} <span className="muted">· stage {stageOf[t.status] ?? '?'}</span></td>
                        {lk && (row ? (
                          <>
                            <td>{row.currency} · {row.tenor}</td>
                            <td>{row.matched_by || <span className="muted">not found</span>}</td>
                            <td>{row.deal_status
                              ? <>{row.deal_status} · {row.book_status} <span className="muted">
                                  · stage {row.stage ?? '?'}</span></>
                              : <span className="muted">—</span>}</td>
                            <td>{row.effective_status}</td>
                          </>
                        ) : <td colSpan={4} className="muted">not in the lookup reply</td>)}
                      </tr>
                    )
                  })}
                </tbody>
              </table>

              {lk && (
                <div className="field-hint" style={{ marginTop: 8 }}>
                  {lk.deals_found} platform deal(s) for {lk.issuer}
                  {lk.unmatched_platform_tranches.length > 0 && (
                    <> · {lk.unmatched_platform_tranches.length} platform tranche(s) not ours:{' '}
                      {lk.unmatched_platform_tranches.map(u =>
                        u.display_name || u.issuance_key).join('; ')}</>
                  )}
                </div>
              )}
              {lk?.warnings.length > 0 && (
                <div className="alert alert-warn">
                  {lk.warnings.map((w, i) => <div key={i}>{w}</div>)}
                </div>
              )}
              {lookupError && <div className="alert alert-error">Lookup failed: {lookupError}</div>}

              <div className="btn-row">
                <button className="btn btn-ghost" disabled={deal.dry_run || lookupBusy}
                  onClick={runLookup}>
                  {lookupBusy ? 'Looking up…' : '⌕ Look up'}
                </button>
                {deal.dry_run && <span className="field-hint">a dry-run deal is not on the platform</span>}
              </div>
            </div>
          </div>
        )}

        <LiveOutput logs={logs} running={running} summary={summary} runId={runId} status={runStatus} />
      </div>
    </div>
  )
}
