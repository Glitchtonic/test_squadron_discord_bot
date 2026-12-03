import '@testing-library/jest-dom';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const { dkpApi, handleApiError, showSuccess, auth } = vi.hoisted(() => ({
  dkpApi: {
    getMine: vi.fn(),
    getPools: vi.fn(),
    getLeaderboard: vi.fn(),
    changeRule: vi.fn(),
    createPool: vi.fn(),
    updatePool: vi.fn(),
    exportPool: vi.fn(),
    getOps: vi.fn(),
    getOp: vi.fn(),
    exportOp: vi.fn(),
    payout: vi.fn(),
    moveMember: vi.fn(),
    autofillRoster: vi.fn(),
  },
  handleApiError: vi.fn(),
  showSuccess: vi.fn(),
  auth: { level: 'discord_manager' as string },
}));

vi.mock('../api/endpoints', () => ({ dkpApi }));
vi.mock('../utils/toast', () => ({ handleApiError, showSuccess }));

const ORDER = ['user', 'staff', 'moderator', 'discord_manager', 'bot_admin', 'bot_owner'];
vi.mock('../contexts/AuthContext', () => ({
  useAuth: () => ({
    userHasPermission: (required: string) =>
      ORDER.indexOf(auth.level) >= ORDER.indexOf(required),
  }),
}));

import Dkp from './Dkp';

const rule = (key: string, label: string, active: boolean, weekly = false, amount: number | null = 10) => ({
  key,
  label,
  active,
  amount,
  maximum: amount === null ? null : weekly ? 100 : 100000,
  description: `${label} description`,
  weekly,
});

const mainPool = {
  id: 0,
  name: 'Main',
  description: '',
  member_role_id: null,
  officer_role_id: null,
  active: true,
  is_main: true,
  game_name: 'Star Citizen',
  rules: [rule('attend', 'Op attendance', true), rule('decay', 'Weekly decay', false, true)],
  jobs: { decay: { enabled: false, last_run: null, next_run: null } },
};

describe('Dkp page', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    auth.level = 'discord_manager';
    dkpApi.getMine.mockResolvedValue([{ pool_id: 0, pool_name: 'Main', balance: 42, rank: 3 }]);
    dkpApi.getPools.mockResolvedValue([mainPool]);
    dkpApi.getLeaderboard.mockResolvedValue([{ rank: 1, user_id: '7', name: 'Ace', balance: 90 }]);
    dkpApi.getOps.mockResolvedValue([]);
  });

  it('shows my points, the rules checklist and the leaderboard', async () => {
    render(<Dkp />);

    expect(await screen.findByText('42')).toBeInTheDocument();
    expect(await screen.findByText('Op attendance')).toBeInTheDocument();
    expect(screen.getByText('Weekly decay')).toBeInTheDocument();
    expect(await screen.findByText('Ace')).toBeInTheDocument();
    expect(screen.getByLabelText('Turn off Op attendance')).toHaveTextContent('✅');
    expect(screen.getByLabelText('Turn on Weekly decay')).toHaveTextContent('⬜');
  });

  it('lets managers switch a modifier on', async () => {
    dkpApi.changeRule.mockResolvedValue({
      ...mainPool,
      rules: [mainPool.rules[0], { ...mainPool.rules[1], active: true }],
    });
    render(<Dkp />);

    fireEvent.click(await screen.findByLabelText('Turn on Weekly decay'));

    await waitFor(() => expect(dkpApi.changeRule).toHaveBeenCalledWith(0, 'decay', { enabled: true }));
    expect(await screen.findByLabelText('Turn off Weekly decay')).toBeInTheDocument();
  });

  it('is read-only for staff and hides pool creation', async () => {
    auth.level = 'staff';
    render(<Dkp />);

    const toggle = await screen.findByLabelText('Turn on Weekly decay');
    expect(toggle).toBeDisabled();
    expect(screen.queryByText('New pool')).not.toBeInTheDocument();
  });

  it('shows only my points to regular members', async () => {
    auth.level = 'user';
    render(<Dkp />);

    expect(await screen.findByText('42')).toBeInTheDocument();
    expect(dkpApi.getPools).not.toHaveBeenCalled();
    expect(screen.queryByText('Ops')).not.toBeInTheDocument();
  });

  it('confirms an ended op payout', async () => {
    auth.level = 'moderator';
    dkpApi.getOps.mockResolvedValue([
      { id: 5, name: 'Escort', status: 'ended', leader_id: '1', channel_ids: ['10'], started_at: 1, ended_at: 2, pool_id: 0, pool_name: 'Main' },
    ]);
    dkpApi.getOp.mockResolvedValue({
      id: 5, name: 'Escort', status: 'ended', leader_id: '1', leader_name: 'Lead', channel_ids: ['10'],
      started_at: 1, ended_at: 2, pool_id: 0, pool_name: 'Main', rules: [], checks: [],
      squads: [
        { id: 1, name: 'Alpha', slots: 2, channel_id: null, members: [{ user_id: '1', name: 'Lead' }] },
        {
          id: 2, name: 'Polaris', slots: 3, kind: 'ship', seats: ['Pilot', 'Gunner', 'Gunner'], channel_id: null,
          members: [{ user_id: '2', name: 'Ace', seat: 'Gunner' }],
        },
      ],
      report: [{ user_id: '1', name: 'Lead', minutes: 60, attended: true, ready_count: 1, trap_presses: 0, ignored: 0, in_game: true, items: [{ label: 'Attendance', amount: 10 }], total: 10 }],
    });
    dkpApi.payout.mockResolvedValue({ success: true, status: 'paid', entries: 1, total: 10 });
    render(<Dkp />);

    fireEvent.click(await screen.findByRole('tab', { name: 'Ops' }));
    fireEvent.click(await screen.findByText('#5 Escort'));
    expect(await screen.findByText('Alpha')).toBeInTheDocument();
    expect(screen.getByText('1/2')).toBeInTheDocument();
    expect(screen.getByText('🚀 Polaris')).toBeInTheDocument();
    expect(screen.queryByLabelText('Bench')).not.toBeInTheDocument();
    expect(screen.getByText('Pilot (open)')).toBeInTheDocument();
    expect(screen.getByText('Gunner (open)')).toBeInTheDocument();
    fireEvent.click(await screen.findByText('Confirm payout (+10)'));

    await waitFor(() => expect(dkpApi.payout).toHaveBeenCalledWith(5, 'confirm'));
    expect(showSuccess).toHaveBeenCalledWith('Paid 1 member(s), +10 DKP');
  });

  it('drags a member from the bench into a ship seat', async () => {
    const ship = {
      id: 2, name: 'Bravo', ship: 'Polaris', slots: 2, kind: 'ship', seats: ['Pilot', 'Gunner'],
      channel_id: null, members: [],
    };
    dkpApi.getOps.mockResolvedValue([
      { id: 6, name: 'Patrol', status: 'live', leader_id: '1', channel_ids: ['10'], started_at: 1, ended_at: null, pool_id: 0, pool_name: 'Main' },
    ]);
    dkpApi.getOp.mockResolvedValue({
      id: 6, name: 'Patrol', status: 'live', leader_id: '1', leader_name: 'Lead', channel_ids: ['10'],
      started_at: 1, ended_at: null, pool_id: 0, pool_name: 'Main', rules: [], checks: [], report: [],
      squads: [ship], bench: [{ user_id: '3', name: 'Cass' }],
    });
    dkpApi.moveMember.mockResolvedValue({
      success: true,
      squads: [{ ...ship, members: [{ user_id: '3', name: 'Cass', seat: 'Gunner' }] }],
      bench: [],
    });
    render(<Dkp />);

    fireEvent.click(await screen.findByRole('tab', { name: 'Ops' }));
    fireEvent.click(await screen.findByText('#6 Patrol'));
    expect(await screen.findByText('🚀 Bravo · Polaris')).toBeInTheDocument();

    const data = { getData: () => '3', setData: vi.fn() };
    fireEvent.drop(screen.getByText('Gunner (open)'), { dataTransfer: data });

    await waitFor(() => expect(dkpApi.moveMember).toHaveBeenCalledWith(6, '3', 2, 'Gunner'));
    expect(await screen.findByText('Everyone is placed')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Move Cass'), { target: { value: 'bench' } });
    await waitFor(() => expect(dkpApi.moveMember).toHaveBeenLastCalledWith(6, '3', null, null));

    dkpApi.autofillRoster.mockResolvedValue({
      success: true,
      placed: 1,
      squads: [{ ...ship, members: [{ user_id: '3', name: 'Cass', seat: 'Pilot' }] }],
      bench: [],
    });
    dkpApi.moveMember.mockResolvedValue({ success: true, squads: [ship], bench: [{ user_id: '3', name: 'Cass' }] });
    fireEvent.change(screen.getByLabelText('Move Cass'), { target: { value: 'bench' } });
    fireEvent.click(await screen.findByText('🎲 Auto-fill bench'));
    await waitFor(() => expect(dkpApi.autofillRoster).toHaveBeenCalledWith(6));
    expect(showSuccess).toHaveBeenCalledWith('Placed 1 member(s)');
  });
});
