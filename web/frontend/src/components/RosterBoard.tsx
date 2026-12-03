import { useState, type DragEvent } from 'react';
import { dkpApi, type OpBenchMember, type OpSquad } from '../api/endpoints';
import { handleApiError, showSuccess } from '../utils/toast';

/**
 * Drag-and-drop roster for a live op: drag a member card from the bench (or
 * another squad) onto a squad or a specific open role spot, or auto-fill the bench. Every card
 * also has a "Move to" menu, so it works without a mouse and on phones.
 * Each move saves straight away and the bot refreshes the Discord roster card.
 */

const DRAG_TYPE = 'text/plain';

interface Target {
  squadId: number | null;
  seat: string | null;
}

/** Open seats per role ("Gunner" twice when two gunner seats are free). */
function freeSeats(sq: OpSquad): string[] {
  if (!sq.seats || sq.seats.length === 0) return [];
  const left = [...sq.seats];
  for (const m of sq.members) {
    const i = m.seat ? left.indexOf(m.seat) : -1;
    if (i >= 0) left.splice(i, 1);
  }
  return left;
}

function targetValue(t: Target): string {
  return t.squadId === null ? 'bench' : `${t.squadId}:${t.seat ?? ''}`;
}

function parseTarget(value: string): Target {
  if (value === 'bench') return { squadId: null, seat: null };
  const [id, seat] = value.split(/:(.*)/s);
  return { squadId: Number(id), seat: seat || null };
}

function squadTitle(sq: OpSquad): string {
  const name = sq.ship ? `${sq.name} · ${sq.ship}` : sq.name;
  return sq.kind === 'ship' || sq.ship ? `🚀 ${name}` : name;
}

export default function RosterBoard({
  opId,
  squads,
  bench,
  editable,
  onChange,
}: {
  opId: number;
  squads: OpSquad[];
  bench: OpBenchMember[];
  editable: boolean;
  onChange: (squads: OpSquad[], bench: OpBenchMember[]) => void;
}) {
  const [hover, setHover] = useState<string | null>(null);
  const [saving, setSaving] = useState<string | null>(null);

  const move = async (userId: string, target: Target) => {
    setSaving(userId);
    try {
      const result = await dkpApi.moveMember(opId, userId, target.squadId, target.seat);
      onChange(result.squads, result.bench);
    } catch (err) {
      handleApiError(err, 'Could not move that member');
    } finally {
      setSaving(null);
    }
  };

  const [autoBusy, setAutoBusy] = useState(false);
  const autofill = async () => {
    setAutoBusy(true);
    try {
      const result = await dkpApi.autofillRoster(opId);
      onChange(result.squads, result.bench);
      showSuccess(
        result.bench.length
          ? `Placed ${result.placed}; ${result.bench.length} didn't fit`
          : `Placed ${result.placed} member(s)`,
      );
    } catch (err) {
      handleApiError(err, 'Auto-fill failed');
    } finally {
      setAutoBusy(false);
    }
  };

  const dropProps = (target: Target) => {
    const key = targetValue(target);
    if (!editable) return {};
    return {
      onDragOver: (e: DragEvent) => {
        e.preventDefault();
        e.stopPropagation();
        setHover(key);
      },
      onDragLeave: () => setHover((h) => (h === key ? null : h)),
      onDrop: (e: DragEvent) => {
        e.preventDefault();
        e.stopPropagation();
        setHover(null);
        const userId = e.dataTransfer.getData(DRAG_TYPE);
        if (userId) void move(userId, target);
      },
      'data-drop': key,
    };
  };

  const options: { value: string; label: string }[] = [
    { value: 'bench', label: 'Bench' },
    ...squads.flatMap((sq) =>
      sq.seats && sq.seats.length > 0
        ? [...new Set(sq.seats)].map((seat) => ({
            value: `${sq.id}:${seat}`,
            label: `${squadTitle(sq)} · ${seat}`,
          }))
        : [{ value: `${sq.id}:`, label: squadTitle(sq) }],
    ),
  ];

  const card = (m: { user_id: string; name: string; seat?: string | null }, here: Target) => (
    <li
      key={m.user_id}
      draggable={editable}
      onDragStart={(e) => {
        e.dataTransfer.setData(DRAG_TYPE, m.user_id);
        e.dataTransfer.effectAllowed = 'move';
      }}
      className={`flex items-center justify-between gap-2 rounded bg-slate-800 px-2 py-1 text-sm ${
        editable ? 'cursor-grab active:cursor-grabbing' : ''
      } ${saving === m.user_id ? 'opacity-50' : ''}`}
    >
      <span className="min-w-0 truncate">
        {m.seat && <span className="text-gray-400">{m.seat}: </span>}
        {m.name}
      </span>
      {editable && (
        <select
          aria-label={`Move ${m.name}`}
          className="max-w-[7rem] rounded bg-slate-900 border border-slate-600 text-xs"
          value={targetValue(here)}
          onChange={(e) => void move(m.user_id, parseTarget(e.target.value))}
        >
          {options.map((o) => (
            <option key={o.value} value={o.value}>
              {o.label}
            </option>
          ))}
        </select>
      )}
    </li>
  );

  const zone = (key: string) =>
    hover === key ? 'ring-2 ring-indigo-400' : 'ring-1 ring-slate-700/60';

  return (
    <div className="mt-3">
      {editable && (
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
          <p className="text-xs text-gray-400">
            Drag members onto a squad or role spot. Changes save at once and update the Discord roster card.
          </p>
          <button
            type="button"
            disabled={autoBusy || bench.length === 0}
            onClick={() => void autofill()}
            className="rounded bg-indigo-600 px-3 py-1 text-sm text-white disabled:opacity-50"
          >
            🎲 Auto-fill bench
          </button>
        </div>
      )}
      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
        {editable && (
          <section
            aria-label="Bench"
            className={`rounded bg-slate-900/60 p-2 ${zone('bench')}`}
            {...dropProps({ squadId: null, seat: null })}
          >
            <h4 className="text-sm font-semibold">Bench ({bench.length})</h4>
            <ul className="mt-1 space-y-1">
              {bench.map((m) => card(m, { squadId: null, seat: null }))}
              {bench.length === 0 && <li className="text-xs text-gray-500 italic">Everyone is placed</li>}
            </ul>
          </section>
        )}
        {squads.map((sq) => {
          const whole: Target = { squadId: sq.id, seat: null };
          const open = sq.seats && sq.seats.length > 0
            ? freeSeats(sq)
            : Array.from({ length: Math.max(sq.slots - sq.members.length, 0) }, () => '');
          return (
            <section
              key={sq.id}
              aria-label={squadTitle(sq)}
              className={`rounded bg-slate-900/60 p-2 ${zone(targetValue(whole))}`}
              {...dropProps(whole)}
            >
              <div className="flex items-center justify-between text-sm font-semibold">
                <span>{squadTitle(sq)}</span>
                <span className={sq.members.length >= sq.slots ? 'text-green-400' : 'text-gray-400'}>
                  {sq.members.length}/{sq.slots}
                </span>
              </div>
              <ul className="mt-1 space-y-1">
                {sq.members.map((m) => card(m, { squadId: sq.id, seat: m.seat ?? null }))}
                {open.map((seat, i) => {
                  const t: Target = { squadId: sq.id, seat: seat || null };
                  return (
                    <li
                      key={`open-${i}`}
                      className={`rounded border border-dashed border-slate-600 px-2 py-1 text-xs italic text-gray-500 ${
                        seat && hover === targetValue(t) ? 'ring-2 ring-indigo-400' : ''
                      }`}
                      {...(seat ? dropProps(t) : {})}
                    >
                      {seat ? `${seat} (open)` : 'open'}
                    </li>
                  );
                })}
              </ul>
            </section>
          );
        })}
      </div>
    </div>
  );
}
