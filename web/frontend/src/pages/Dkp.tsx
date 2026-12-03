import { useCallback, useEffect, useState } from 'react';
import {
  dkpApi,
  type DkpLeaderboardEntry,
  type DkpMyBalance,
  type DkpPool,
  type DkpRule,
  type OpDetail,
  type OpStatus,
  type OpSummary,
} from '../api/endpoints';
import { PageHeader } from '../components/layout/PageHeader';
import { Button, Card, Spinner } from '../components/ui';
import { useAuth } from '../contexts/AuthContext';
import { handleApiError, showSuccess } from '../utils/toast';

type Tab = 'pools' | 'ops';

const STATUS_STYLES: Record<OpStatus, string> = {
  live: 'bg-green-900/60 text-green-300',
  ended: 'bg-amber-900/60 text-amber-300',
  paid: 'bg-indigo-900/60 text-indigo-300',
  cancelled: 'bg-slate-700 text-slate-300',
};

const JOB_LABELS: Record<string, string> = {
  decay: 'Decay (weekly + inactivity)',
  allowance: 'Activity allowance + chat bonus',
};

function formatTime(epoch: number | null): string {
  if (!epoch) return '—';
  return new Date(epoch * 1000).toLocaleString();
}

function signed(n: number): string {
  return n > 0 ? `+${n}` : `${n}`;
}

// ---------------------------------------------------------------------------
// My points (every dashboard user)
// ---------------------------------------------------------------------------

function MyPoints() {
  const [items, setItems] = useState<DkpMyBalance[] | null>(null);

  useEffect(() => {
    dkpApi
      .getMine()
      .then(setItems)
      .catch((err) => handleApiError(err, 'Could not load your DKP'));
  }, []);

  if (!items) return null;
  return (
    <Card padding="md" className="mb-4">
      <h3 className="font-semibold mb-2">My points</h3>
      <div className="flex flex-wrap gap-3">
        {items.map((b) => (
          <div key={b.pool_id} className="rounded bg-slate-900/60 px-3 py-2 min-w-[8rem]">
            <div className="text-xs text-gray-400">{b.pool_name}</div>
            <div className="text-lg font-bold">{b.balance.toLocaleString()}</div>
            {b.rank !== null && <div className="text-xs text-gray-400">Rank #{b.rank}</div>}
          </div>
        ))}
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Rules checklist
// ---------------------------------------------------------------------------

function RuleRow({
  rule,
  canEdit,
  onChange,
}: {
  rule: DkpRule;
  canEdit: boolean;
  onChange: (change: { enabled?: boolean; amount?: number }) => Promise<void>;
}) {
  const [draft, setDraft] = useState(rule.amount?.toString() ?? '');
  const [busy, setBusy] = useState(false);

  useEffect(() => setDraft(rule.amount?.toString() ?? ''), [rule.amount]);

  const run = async (change: { enabled?: boolean; amount?: number }) => {
    setBusy(true);
    try {
      await onChange(change);
    } finally {
      setBusy(false);
    }
  };

  const saveAmount = () => {
    const value = Number(draft);
    if (rule.amount === null || draft === '' || value === rule.amount) return;
    if (!Number.isInteger(value) || value < 0 || value > (rule.maximum ?? 100000)) {
      setDraft(rule.amount.toString());
      return;
    }
    void run({ amount: value });
  };

  return (
    <li className="flex items-start gap-3 py-2 border-b border-slate-700/60 last:border-0">
      <button
        type="button"
        aria-label={`${rule.active ? 'Turn off' : 'Turn on'} ${rule.label}`}
        disabled={!canEdit || busy}
        onClick={() => void run({ enabled: !rule.active })}
        className="text-xl leading-none disabled:cursor-default"
      >
        {rule.active ? '✅' : '⬜'}
      </button>
      <div className="flex-1 min-w-0">
        <div className="font-medium">{rule.label}</div>
        <div className="text-sm text-gray-400">{rule.description}</div>
      </div>
      {rule.amount !== null && (
        <input
          aria-label={`${rule.label} amount`}
          className="w-20 rounded bg-slate-900 border border-slate-600 px-2 py-1 text-right disabled:opacity-60"
          inputMode="numeric"
          value={draft}
          disabled={!canEdit || busy}
          onChange={(e) => setDraft(e.target.value.replace(/[^0-9]/g, ''))}
          onBlur={saveAmount}
          onKeyDown={(e) => e.key === 'Enter' && saveAmount()}
        />
      )}
    </li>
  );
}

function RulesCard({
  pool,
  canEdit,
  onPoolChange,
}: {
  pool: DkpPool;
  canEdit: boolean;
  onPoolChange: (pool: DkpPool) => void;
}) {
  const change = async (key: string, delta: { enabled?: boolean; amount?: number }) => {
    try {
      onPoolChange(await dkpApi.changeRule(pool.id, key, delta));
      showSuccess('Rule updated');
    } catch (err) {
      handleApiError(err, 'Could not update the rule');
    }
  };
  const section = (weekly: boolean) =>
    pool.rules
      .filter((r) => r.weekly === weekly)
      .map((r) => (
        <RuleRow
          key={r.key}
          rule={r}
          canEdit={canEdit}
          onChange={(delta) => change(r.key, delta)}
        />
      ));

  return (
    <Card padding="md">
      <h3 className="font-semibold">Rules in effect · {pool.name}</h3>
      <p className="text-xs text-gray-400 mb-2">
        {canEdit
          ? 'Click a box to switch a modifier; edit an amount and press Enter. Live ops keep the rules they started with.'
          : 'Discord managers can change these here or with /op rule.'}
      </p>
      <h4 className="text-sm uppercase tracking-wide text-gray-400 mt-3">Op payouts</h4>
      <ul>{section(false)}</ul>
      <h4 className="text-sm uppercase tracking-wide text-gray-400 mt-4">Weekly</h4>
      <ul>{section(true)}</ul>
      <div className="mt-3 text-sm text-gray-400 space-y-1">
        {Object.entries(pool.jobs).map(([job, status]) => (
          <div key={job}>
            {status.enabled ? '✅' : '⬜'} {JOB_LABELS[job] ?? job}:{' '}
            {!status.enabled
              ? 'off'
              : status.last_run
                ? `last ${formatTime(status.last_run)}, next ${formatTime(status.next_run)}`
                : 'starts its weekly clock within the hour'}
          </div>
        ))}
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Pools tab
// ---------------------------------------------------------------------------

function NewPoolForm({ pools, onCreated }: { pools: DkpPool[]; onCreated: (p: DkpPool) => void }) {
  const [name, setName] = useState('');
  const [officerRole, setOfficerRole] = useState('');
  const [memberRole, setMemberRole] = useState('');
  const [copyFrom, setCopyFrom] = useState(0);
  const [busy, setBusy] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim()) return;
    setBusy(true);
    try {
      const pool = await dkpApi.createPool({
        name: name.trim(),
        officer_role_id: officerRole.trim() || null,
        member_role_id: memberRole.trim() || null,
        copy_rules_from: copyFrom,
      });
      setName('');
      setOfficerRole('');
      setMemberRole('');
      showSuccess(`Created the ${pool.name} pool`);
      onCreated(pool);
    } catch (err) {
      handleApiError(err, 'Could not create the pool');
    } finally {
      setBusy(false);
    }
  };

  const field = 'rounded bg-slate-900 border border-slate-600 px-2 py-1 w-full';
  return (
    <Card padding="md">
      <h3 className="font-semibold mb-2">New pool</h3>
      <form className="grid gap-2 sm:grid-cols-2" onSubmit={submit}>
        <input className={field} placeholder="Name, e.g. Ironclad" value={name} maxLength={32} onChange={(e) => setName(e.target.value)} aria-label="Pool name" />
        <select className={field} value={copyFrom} onChange={(e) => setCopyFrom(Number(e.target.value))} aria-label="Copy rules from">
          {pools.map((p) => (
            <option key={p.id} value={p.id}>Copy rules from {p.name}</option>
          ))}
        </select>
        <input className={field} placeholder="Officer role ID (optional)" value={officerRole} onChange={(e) => setOfficerRole(e.target.value.replace(/[^0-9]/g, ''))} aria-label="Officer role ID" />
        <input className={field} placeholder="Member role ID (optional)" value={memberRole} onChange={(e) => setMemberRole(e.target.value.replace(/[^0-9]/g, ''))} aria-label="Member role ID" />
        <div className="sm:col-span-2">
          <Button type="submit" size="sm" loading={busy} disabled={!name.trim()}>Create pool</Button>
        </div>
      </form>
    </Card>
  );
}

function PoolsTab({ canManage }: { canManage: boolean }) {
  const [pools, setPools] = useState<DkpPool[] | null>(null);
  const [selected, setSelected] = useState(0);
  const [board, setBoard] = useState<DkpLeaderboardEntry[] | null>(null);

  const load = useCallback(async () => {
    try {
      setPools(await dkpApi.getPools());
    } catch (err) {
      handleApiError(err, 'Could not load DKP pools');
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    setBoard(null);
    dkpApi
      .getLeaderboard(selected)
      .then(setBoard)
      .catch((err) => handleApiError(err, 'Could not load the leaderboard'));
  }, [selected]);

  if (!pools) return <Spinner />;
  const pool = pools.find((p) => p.id === selected) ?? pools[0];

  const replacePool = (updated: DkpPool) =>
    setPools((prev) => prev?.map((p) => (p.id === updated.id ? updated : p)) ?? null);

  const archive = async () => {
    try {
      await dkpApi.updatePool(pool.id, { active: false });
      showSuccess(`Archived ${pool.name}`);
      setSelected(0);
      await load();
    } catch (err) {
      handleApiError(err, 'Could not archive the pool');
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap gap-2" role="tablist" aria-label="Pools">
        {pools.map((p) => (
          <button
            key={p.id}
            role="tab"
            aria-selected={p.id === pool.id}
            onClick={() => setSelected(p.id)}
            className={`px-3 py-1.5 rounded-full text-sm ${p.id === pool.id ? 'bg-indigo-600 text-white' : 'bg-slate-800 text-gray-300 hover:bg-slate-700'}`}
          >
            {p.name}
          </button>
        ))}
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <RulesCard pool={pool} canEdit={canManage} onPoolChange={replacePool} />
        <Card padding="md">
          <div className="flex items-center justify-between mb-2">
            <h3 className="font-semibold">Leaderboard · {pool.name}</h3>
            <Button size="sm" variant="secondary" onClick={() => void dkpApi.exportPool(pool.id).catch((err) => handleApiError(err, 'Export failed'))}>
              Export CSV
            </Button>
          </div>
          {!board ? (
            <Spinner />
          ) : board.length === 0 ? (
            <p className="text-sm text-gray-400">No one has points in this pool yet.</p>
          ) : (
            <table className="w-full text-sm">
              <tbody>
                {board.map((e) => (
                  <tr key={e.user_id} className="border-b border-slate-700/60 last:border-0">
                    <td className="py-1.5 w-10 text-gray-400">#{e.rank}</td>
                    <td className="py-1.5">{e.name}</td>
                    <td className="py-1.5 text-right font-semibold">{e.balance.toLocaleString()}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {canManage && !pool.is_main && (
            <div className="mt-4">
              <Button size="sm" variant="danger" onClick={() => void archive()}>
                Archive pool
              </Button>
            </div>
          )}
        </Card>
      </div>

      {canManage && (
        <NewPoolForm
          pools={pools}
          onCreated={(p) => {
            setPools((prev) => [...(prev ?? []), p]);
            setSelected(p.id);
          }}
        />
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Ops tab
// ---------------------------------------------------------------------------

function OpPanel({
  opId,
  canPay,
  onChanged,
}: {
  opId: number;
  canPay: boolean;
  onChanged: () => void;
}) {
  const [op, setOp] = useState<OpDetail | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(() => {
    dkpApi
      .getOp(opId)
      .then(setOp)
      .catch((err) => handleApiError(err, 'Could not load the op'));
  }, [opId]);

  useEffect(() => {
    setOp(null);
    load();
  }, [load]);

  const act = async (action: 'confirm' | 'cancel') => {
    setBusy(true);
    try {
      const result = await dkpApi.payout(opId, action);
      showSuccess(
        action === 'confirm'
          ? `Paid ${result.entries} member(s), ${signed(result.total)} DKP`
          : 'Op cancelled',
      );
      load();
      onChanged();
    } catch (err) {
      handleApiError(err, 'Payout failed');
    } finally {
      setBusy(false);
    }
  };

  if (!op) return <Spinner />;
  const total = op.report.reduce((sum, r) => sum + r.total, 0);
  return (
    <Card padding="md">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 className="font-semibold">
            Op #{op.id}: {op.name}{' '}
            <span className={`ml-1 rounded px-2 py-0.5 text-xs ${STATUS_STYLES[op.status]}`}>{op.status}</span>
          </h3>
          <p className="text-sm text-gray-400">
            Leader {op.leader_name} · {op.pool_name} pool · {formatTime(op.started_at)}
            {op.ended_at ? ` → ${formatTime(op.ended_at)}` : ' (live)'}
          </p>
        </div>
        <div className="flex gap-2">
          <Button size="sm" variant="secondary" onClick={() => void dkpApi.exportOp(op.id).catch((err) => handleApiError(err, 'Export failed'))}>
            Export CSV
          </Button>
          {canPay && op.status === 'ended' && (
            <>
              <Button size="sm" loading={busy} onClick={() => void act('confirm')}>
                Confirm payout ({signed(total)})
              </Button>
              <Button size="sm" variant="danger" disabled={busy} onClick={() => void act('cancel')}>
                Cancel op
              </Button>
            </>
          )}
        </div>
      </div>

      {op.checks.length > 0 && (
        <div className="mt-3 flex flex-wrap gap-2 text-xs">
          {op.checks.map((c) => (
            <span key={c.id} className="rounded bg-slate-900/60 px-2 py-1">
              {c.mode === 'trap' ? '🪤 Trap' : c.mode === 'roll' ? '📋 Roll call' : '✅ Ready'} ·{' '}
              {c.ready}/{c.expected} pressed
              {c.require_in_game ? ' · in game only' : ''}
            </span>
          ))}
        </div>
      )}

      {op.squads.length > 0 && (
        <div className="mt-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
          {op.squads.map((sq) => (
            <div key={sq.id} className="rounded bg-slate-900/60 p-2">
              <div className="flex items-center justify-between text-sm font-semibold">
                <span>{sq.name}</span>
                <span className={sq.members.length >= sq.slots ? 'text-green-400' : 'text-gray-400'}>
                  {sq.members.length}/{sq.slots}
                </span>
              </div>
              <ul className="mt-1 text-sm">
                {sq.members.map((m) => (
                  <li key={m.user_id}>{m.name}</li>
                ))}
                {Array.from({ length: Math.max(sq.slots - sq.members.length, 0) }).map((_, i) => (
                  <li key={`open-${i}`} className="text-gray-500 italic">open</li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      )}

      <div className="mt-3 overflow-x-auto">
        <table className="w-full text-sm">
          <thead className="text-left text-gray-400">
            <tr>
              <th className="py-1.5">Member</th>
              <th className="py-1.5 text-right">Minutes</th>
              <th className="py-1.5 text-center">Ready</th>
              <th className="py-1.5 text-center">In game</th>
              <th className="py-1.5">Breakdown</th>
              <th className="py-1.5 text-right">DKP</th>
            </tr>
          </thead>
          <tbody>
            {op.report.map((r) => (
              <tr key={r.user_id} className="border-t border-slate-700/60">
                <td className="py-1.5">{r.name}</td>
                <td className="py-1.5 text-right">{r.minutes}</td>
                <td className="py-1.5 text-center">
                  {r.ready_count}
                  {r.trap_presses ? ` · 🪤${r.trap_presses}` : ''}
                </td>
                <td className="py-1.5 text-center">{r.in_game ? '🎮' : ''}</td>
                <td className="py-1.5 text-xs text-gray-400">
                  {r.items.map((i) => `${i.label} ${signed(i.amount)}`).join(', ')}
                </td>
                <td className="py-1.5 text-right font-semibold">{signed(r.total)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {op.report.length === 0 && <p className="text-sm text-gray-400 mt-2">Nobody was in voice for this op.</p>}
      </div>
    </Card>
  );
}

function OpsTab({ canPay }: { canPay: boolean }) {
  const [status, setStatus] = useState<OpStatus | ''>('');
  const [ops, setOps] = useState<OpSummary[] | null>(null);
  const [openId, setOpenId] = useState<number | null>(null);

  const load = useCallback(() => {
    dkpApi
      .getOps(status || undefined)
      .then(setOps)
      .catch((err) => handleApiError(err, 'Could not load ops'));
  }, [status]);

  useEffect(() => {
    load();
  }, [load]);

  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2">
        <label htmlFor="op-status" className="text-sm text-gray-400">Status</label>
        <select
          id="op-status"
          className="rounded bg-slate-900 border border-slate-600 px-2 py-1"
          value={status}
          onChange={(e) => setStatus(e.target.value as OpStatus | '')}
        >
          <option value="">All</option>
          <option value="live">Live</option>
          <option value="ended">Waiting for payout</option>
          <option value="paid">Paid</option>
          <option value="cancelled">Cancelled</option>
        </select>
      </div>
      {!ops ? (
        <Spinner />
      ) : ops.length === 0 ? (
        <p className="text-sm text-gray-400">No ops yet. Start one in Discord with /op start.</p>
      ) : (
        <Card padding="none">
          <ul>
            {ops.map((op) => (
              <li key={op.id}>
                <button
                  type="button"
                  onClick={() => setOpenId(op.id === openId ? null : op.id)}
                  className={`w-full flex flex-wrap items-center gap-2 px-4 py-2 text-left hover:bg-slate-700/40 ${op.id === openId ? 'bg-slate-700/40' : ''}`}
                >
                  <span className="font-medium">#{op.id} {op.name}</span>
                  <span className={`rounded px-2 py-0.5 text-xs ${STATUS_STYLES[op.status]}`}>{op.status}</span>
                  <span className="text-xs text-gray-400">{op.pool_name} pool · {formatTime(op.started_at)}</span>
                </button>
              </li>
            ))}
          </ul>
        </Card>
      )}
      {openId !== null && <OpPanel opId={openId} canPay={canPay} onChanged={load} />}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Page
// ---------------------------------------------------------------------------

export default function Dkp() {
  const { userHasPermission } = useAuth();
  const isStaff = userHasPermission('staff');
  const [tab, setTab] = useState<Tab>('pools');

  return (
    <div>
      <PageHeader title="DKP & Ops" subtitle="Pools, rules, leaderboards and op payouts" />
      <MyPoints />
      {isStaff && (
        <>
          <div className="flex gap-2 mb-4" role="tablist" aria-label="DKP sections">
            {(['pools', 'ops'] as Tab[]).map((t) => (
              <button
                key={t}
                role="tab"
                aria-selected={tab === t}
                onClick={() => setTab(t)}
                className={`px-4 py-2 rounded ${tab === t ? 'bg-indigo-600 text-white' : 'bg-slate-800 text-gray-300 hover:bg-slate-700'}`}
              >
                {t === 'pools' ? 'Pools & rules' : 'Ops'}
              </button>
            ))}
          </div>
          {tab === 'pools' ? (
            <PoolsTab canManage={userHasPermission('discord_manager')} />
          ) : (
            <OpsTab canPay={userHasPermission('moderator')} />
          )}
        </>
      )}
    </div>
  );
}
