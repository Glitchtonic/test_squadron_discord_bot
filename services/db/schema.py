"""
Canonical schema definition (version=1).

Schema definitions for the Discord bot's database. This module centralizes
all table creation logic to ensure consistency and avoid duplication.
"""

import aiosqlite

from utils.logging import get_logger

logger = get_logger(__name__)


async def _ensure_column(
    db: aiosqlite.Connection, table: str, column: str, definition: str
) -> None:
    """Add ``column`` to ``table`` if an older database lacks it.

    AI Notes:
        ``table``, ``column`` and ``definition`` are fixed strings from this
        module, never user input, so building the ALTER statement is safe.
    """
    cursor = await db.execute(f"PRAGMA table_info({table})")
    existing = {str(row[1]) for row in await cursor.fetchall()}
    if column not in existing:
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        logger.info(
            "Added missing column to table",
            extra={"table": table, "column": column},
        )


async def _migrate_dkp_balances_to_pools(db: aiosqlite.Connection) -> None:
    """Rebuild ``dkp_balances`` with a pool column if an older database lacks it.

    AI Notes:
        SQLite can't change a primary key in place, so the table is copied
        into a new one keyed by (guild_id, pool_id, user_id). Every existing
        balance lands in pool 0, the guild's Main pool.
    """
    cursor = await db.execute("PRAGMA table_info(dkp_balances)")
    existing = {str(row[1]) for row in await cursor.fetchall()}
    if "pool_id" in existing:
        return
    await db.execute("DROP INDEX IF EXISTS idx_dkp_balances_leaderboard")
    await db.execute(
        """
        CREATE TABLE dkp_balances_pooled (
            guild_id    INTEGER NOT NULL,
            pool_id     INTEGER NOT NULL DEFAULT 0,
            user_id     INTEGER NOT NULL,
            balance     INTEGER NOT NULL DEFAULT 0,
            updated_at  INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            PRIMARY KEY (guild_id, pool_id, user_id)
        )
        """
    )
    await db.execute(
        """
        INSERT INTO dkp_balances_pooled (guild_id, pool_id, user_id, balance, updated_at)
        SELECT guild_id, 0, user_id, balance, updated_at FROM dkp_balances
        """
    )
    await db.execute("DROP TABLE dkp_balances")
    await db.execute("ALTER TABLE dkp_balances_pooled RENAME TO dkp_balances")
    logger.info("Migrated dkp_balances to per-pool balances")


async def _ensure_ticket_categories_columns(db: aiosqlite.Connection) -> None:
    """Ensure ticket category compatibility columns exist."""
    cursor = await db.execute("PRAGMA table_info(ticket_categories)")
    rows = await cursor.fetchall()
    existing_columns = {str(row[1]) for row in rows}

    if "channel_id" not in existing_columns:
        await db.execute(
            "ALTER TABLE ticket_categories "
            "ADD COLUMN channel_id INTEGER NOT NULL DEFAULT 0"
        )
        logger.info(
            "Added missing column to table",
            extra={"table": "ticket_categories", "column": "channel_id"},
        )

    if "prerequisite_role_ids_all" not in existing_columns:
        await db.execute(
            "ALTER TABLE ticket_categories "
            "ADD COLUMN prerequisite_role_ids_all TEXT NOT NULL DEFAULT '[]'"
        )
        logger.info(
            "Added missing column to table",
            extra={
                "table": "ticket_categories",
                "column": "prerequisite_role_ids_all",
            },
        )

    if "prerequisite_role_ids_any" not in existing_columns:
        await db.execute(
            "ALTER TABLE ticket_categories "
            "ADD COLUMN prerequisite_role_ids_any TEXT NOT NULL DEFAULT '[]'"
        )
        logger.info(
            "Added missing column to table",
            extra={
                "table": "ticket_categories",
                "column": "prerequisite_role_ids_any",
            },
        )


async def _ensure_ticket_channel_config_columns(db: aiosqlite.Connection) -> None:
    """Ensure ticket channel config compatibility columns exist."""
    cursor = await db.execute("PRAGMA table_info(ticket_channel_configs)")
    rows = await cursor.fetchall()
    existing_columns = {str(row[1]) for row in rows}

    if "enable_public_button" not in existing_columns:
        await db.execute(
            "ALTER TABLE ticket_channel_configs "
            "ADD COLUMN enable_public_button INTEGER NOT NULL DEFAULT 0"
        )
        logger.info(
            "Added missing column to table",
            extra={
                "table": "ticket_channel_configs",
                "column": "enable_public_button",
            },
        )

    if "public_button_text" not in existing_columns:
        await db.execute(
            "ALTER TABLE ticket_channel_configs "
            "ADD COLUMN public_button_text TEXT NOT NULL "
            "DEFAULT 'Create Public Ticket'"
        )
        logger.info(
            "Added missing column to table",
            extra={
                "table": "ticket_channel_configs",
                "column": "public_button_text",
            },
        )

    if "public_button_emoji" not in existing_columns:
        await db.execute(
            "ALTER TABLE ticket_channel_configs "
            "ADD COLUMN public_button_emoji TEXT DEFAULT '🌐'"
        )
        logger.info(
            "Added missing column to table",
            extra={
                "table": "ticket_channel_configs",
                "column": "public_button_emoji",
            },
        )

    if "private_button_color" not in existing_columns:
        await db.execute(
            "ALTER TABLE ticket_channel_configs "
            "ADD COLUMN private_button_color TEXT DEFAULT NULL"
        )
        logger.info(
            "Added missing column to table",
            extra={
                "table": "ticket_channel_configs",
                "column": "private_button_color",
            },
        )

    if "public_button_color" not in existing_columns:
        await db.execute(
            "ALTER TABLE ticket_channel_configs "
            "ADD COLUMN public_button_color TEXT DEFAULT NULL"
        )
        logger.info(
            "Added missing column to table",
            extra={
                "table": "ticket_channel_configs",
                "column": "public_button_color",
            },
        )

    if "button_order" not in existing_columns:
        await db.execute(
            "ALTER TABLE ticket_channel_configs "
            "ADD COLUMN button_order TEXT NOT NULL DEFAULT 'private_first'"
        )
        logger.info(
            "Added missing column to table",
            extra={
                "table": "ticket_channel_configs",
                "column": "button_order",
            },
        )


async def ensure_ticket_schema_compatibility(db: aiosqlite.Connection) -> None:
    """Ensure ticket schema compatibility columns exist on legacy databases."""
    await _ensure_ticket_categories_columns(db)
    await _ensure_ticket_channel_config_columns(db)


async def init_schema(db: aiosqlite.Connection) -> None:
    """
    Initialize the database schema with all required tables.

    Args:
        db: An open database connection
    """
    # Enable foreign key constraints
    await db.execute("PRAGMA foreign_keys=ON")

    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at INTEGER DEFAULT (strftime('%s','now'))
        )
        """
    )

    # Seed canonical version row (idempotent)
    await db.execute(
        """
        INSERT OR IGNORE INTO schema_migrations (version, applied_at)
        VALUES (1, strftime('%s','now'))
        """
    )

    # Verification table (final structure; membership_status column removed)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS verification (
            user_id INTEGER PRIMARY KEY,
            rsi_handle TEXT NOT NULL UNIQUE,
            last_updated INTEGER DEFAULT 0,
            verification_payload TEXT,
            needs_reverify INTEGER DEFAULT 0,
            needs_reverify_at INTEGER DEFAULT 0,
            community_moniker TEXT,
            main_orgs TEXT DEFAULT NULL,
            affiliate_orgs TEXT DEFAULT NULL
        )
        """
    )

    # Indexes for verification search performance
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_verification_user_id ON verification(user_id)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_verification_rsi_handle ON verification(rsi_handle)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_verification_moniker ON verification(community_moniker)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_verification_last_updated ON verification(last_updated DESC)"
    )

    # User guild membership tracking - tracks which guilds each verified user is active in
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS user_guild_membership (
            user_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL,
            joined_at INTEGER DEFAULT (strftime('%s','now')),
            last_seen INTEGER DEFAULT (strftime('%s','now')),
            PRIMARY KEY (user_id, guild_id)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_guild_membership_user ON user_guild_membership(user_id)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_guild_membership_guild ON user_guild_membership(guild_id)"
    )

    # Guild settings
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS guild_settings (
            guild_id INTEGER NOT NULL,
            key TEXT NOT NULL,
            value TEXT,
            PRIMARY KEY (guild_id, key)
        )
        """
    )

    # Audit trail for guild_settings changes
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS guild_settings_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            key TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            changed_by_user_id INTEGER,
            changed_at INTEGER DEFAULT (strftime('%s','now'))
        )
        """
    )

    # Voice channels (authoritative table)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS voice_channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            jtc_channel_id INTEGER NOT NULL,
            owner_id INTEGER NOT NULL,
            voice_channel_id INTEGER NOT NULL UNIQUE,
            created_at INTEGER DEFAULT (strftime('%s','now')),
            last_activity INTEGER DEFAULT (strftime('%s','now')),
            is_active INTEGER DEFAULT 1,
            previous_owner_id INTEGER
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_voice_channels_owner ON voice_channels(owner_id, guild_id, jtc_channel_id)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_voice_channels_active ON voice_channels(guild_id, jtc_channel_id, is_active)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_voice_channels_voice_channel_id ON voice_channels(voice_channel_id)"
    )

    # Voice cooldowns
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS voice_cooldowns (
            guild_id INTEGER NOT NULL,
            jtc_channel_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            timestamp INTEGER NOT NULL,
            PRIMARY KEY (guild_id, jtc_channel_id, user_id)
        )
        """
    )

    # Channel settings
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS channel_settings (
            guild_id INTEGER NOT NULL,
            jtc_channel_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            channel_name TEXT,
            user_limit INTEGER,
            lock INTEGER DEFAULT 0,
            PRIMARY KEY (guild_id, jtc_channel_id, user_id)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_cs_scope_user ON channel_settings(guild_id, jtc_channel_id, user_id)"
    )

    # Channel permissions
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS channel_permissions (
            guild_id INTEGER NOT NULL,
            jtc_channel_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            target_type TEXT NOT NULL,  -- 'user' or 'role' or 'everyone'
            permission TEXT NOT NULL,   -- 'permit' or 'reject'
            PRIMARY KEY (guild_id, jtc_channel_id, user_id, target_id, target_type)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_cp_scope_user_target ON channel_permissions(guild_id, jtc_channel_id, user_id, target_id, target_type)"
    )

    # Channel PTT settings
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS channel_ptt_settings (
            guild_id INTEGER NOT NULL,
            jtc_channel_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            target_type TEXT NOT NULL,  -- 'user', 'role', or 'everyone'
            ptt_enabled BOOLEAN NOT NULL,
            PRIMARY KEY (guild_id, jtc_channel_id, user_id, target_id, target_type)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_ptt_scope_user_target ON channel_ptt_settings(guild_id, jtc_channel_id, user_id, target_id, target_type)"
    )

    # Per-channel settings keyed by voice channel id for multi-channel support
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS voice_channel_settings (
            guild_id INTEGER NOT NULL,
            jtc_channel_id INTEGER NOT NULL,
            owner_id INTEGER NOT NULL,
            voice_channel_id INTEGER NOT NULL,
            setting_key TEXT NOT NULL,
            setting_value TEXT,
            PRIMARY KEY (guild_id, jtc_channel_id, owner_id, voice_channel_id, setting_key),
            FOREIGN KEY (voice_channel_id)
                REFERENCES voice_channels(voice_channel_id)
                ON DELETE CASCADE
        )
        """
    )

    # Channel priority speaker settings
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS channel_priority_speaker_settings (
            guild_id INTEGER NOT NULL,
            jtc_channel_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            target_type TEXT NOT NULL,  -- 'user' or 'role'
            priority_enabled BOOLEAN NOT NULL,
            PRIMARY KEY (guild_id, jtc_channel_id, user_id, target_id, target_type)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_priority_scope_user_target ON channel_priority_speaker_settings(guild_id, jtc_channel_id, user_id, target_id, target_type)"
    )

    # Channel soundboard settings
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS channel_soundboard_settings (
            guild_id INTEGER NOT NULL,
            jtc_channel_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            target_type TEXT NOT NULL,  -- 'user', 'role', or 'everyone'
            soundboard_enabled BOOLEAN NOT NULL,
            PRIMARY KEY (guild_id, jtc_channel_id, user_id, target_id, target_type)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_soundboard_scope_user_target ON channel_soundboard_settings(guild_id, jtc_channel_id, user_id, target_id, target_type)"
    )

    # Missing role warnings table
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS missing_role_warnings (
            guild_id INTEGER PRIMARY KEY,
            reported_at INTEGER NOT NULL
        )
        """
    )

    # Rate limits table (primary key on user_id+action)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS rate_limits (
            user_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            attempt_count INTEGER DEFAULT 0,
            first_attempt INTEGER DEFAULT 0,
            PRIMARY KEY (user_id, action)
        )
        """
    )

    # Index for faster cleanup queries on rate_limits
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_rate_limits_first_attempt ON rate_limits(action, first_attempt)"
    )

    # Auto-recheck state
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS auto_recheck_state (
            user_id INTEGER PRIMARY KEY,
            last_auto_recheck INTEGER DEFAULT 0,
            next_retry_at INTEGER DEFAULT 0,
            fail_count INTEGER DEFAULT 0,
            last_error TEXT
        )
        """
    )

    # User JTC preferences (for deterministic inactive channel selection)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS user_jtc_preferences (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            last_used_jtc_channel_id INTEGER NOT NULL,
            updated_at INTEGER DEFAULT (strftime('%s','now')),
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_jtc_preferences_updated ON user_jtc_preferences(updated_at)"
    )

    # Announcement events table
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS announcement_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER,
            user_id INTEGER NOT NULL,
            old_status TEXT,
            new_status TEXT,
            event_type TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            announced_at INTEGER DEFAULT NULL
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_announcement_events_user_id ON announcement_events(user_id)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_announcement_events_guild_id ON announcement_events(guild_id)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_announcement_events_announced_at ON announcement_events(announced_at)"
    )

    # Admin action audit log
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_action_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp INTEGER NOT NULL DEFAULT (strftime('%s', 'now')),
            admin_user_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            target_user_id INTEGER,
            details TEXT,
            status TEXT DEFAULT 'success'
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_admin_action_log_guild ON admin_action_log(guild_id)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_admin_action_log_timestamp ON admin_action_log(timestamp)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_admin_action_log_admin ON admin_action_log(admin_user_id)"
    )
    # Composite index for common query pattern: pending announcements by guild
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_announcement_events_pending ON announcement_events(guild_id, announced_at) WHERE announced_at IS NULL"
    )

    # Pending role-sync queue: tracks grant/revoke operations that failed due
    # to transient Discord API errors and should be retried automatically.
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS pending_role_sync (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id    INTEGER NOT NULL,
            user_id     INTEGER NOT NULL,
            role_id     INTEGER NOT NULL,
            action      TEXT    NOT NULL CHECK (action IN ('grant', 'revoke')),
            reason      TEXT,
            created_at  INTEGER NOT NULL DEFAULT (strftime('%s', 'now')),
            next_retry_at INTEGER NOT NULL DEFAULT 0,
            fail_count  INTEGER NOT NULL DEFAULT 0,
            last_error  TEXT
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_pending_role_sync_retry ON pending_role_sync(next_retry_at)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_pending_role_sync_guild ON pending_role_sync(guild_id)"
    )

    # New-member role assignments (tracks temporary role given on first verification)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS new_member_roles (
            guild_id    INTEGER NOT NULL,
            user_id     INTEGER NOT NULL,
            role_id     INTEGER NOT NULL,
            assigned_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            expires_at  INTEGER NOT NULL,
            removed_at  INTEGER DEFAULT NULL,
            removed_reason TEXT DEFAULT NULL,
            active      INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_new_member_roles_active ON new_member_roles(active, expires_at)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_new_member_roles_guild ON new_member_roles(guild_id)"
    )

    # -------------------------------------------------------------------------
    # Ticketing System
    # -------------------------------------------------------------------------

    # Ticket categories (per-guild, selectable by users when creating a ticket)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS ticket_categories (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id    INTEGER NOT NULL,
            channel_id  INTEGER NOT NULL DEFAULT 0,
            name        TEXT    NOT NULL,
            description TEXT    DEFAULT '',
            welcome_message TEXT DEFAULT '',
            role_ids    TEXT    DEFAULT '[]',
            prerequisite_role_ids_all TEXT DEFAULT '[]',
            prerequisite_role_ids_any TEXT DEFAULT '[]',
            emoji       TEXT    DEFAULT NULL,
            sort_order  INTEGER NOT NULL DEFAULT 0,
            created_at  INTEGER NOT NULL DEFAULT (strftime('%s','now'))
        )
        """
    )
    await _ensure_ticket_categories_columns(db)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_ticket_categories_guild ON ticket_categories(guild_id)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_ticket_categories_guild_channel ON ticket_categories(guild_id, channel_id)"
    )

    # Ticket channel configs (per-channel panel customization)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS ticket_channel_configs (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id            INTEGER NOT NULL,
            channel_id          INTEGER NOT NULL,
            panel_title         TEXT    NOT NULL DEFAULT '🎫 Support Tickets',
            panel_description   TEXT    NOT NULL DEFAULT 'Need help? Click the button below to open a support ticket.\n\nA private thread will be created for you and a staff member will assist you as soon as possible.',
            panel_color         TEXT    NOT NULL DEFAULT '0099FF',
            button_text         TEXT    NOT NULL DEFAULT 'Create Ticket',
            button_emoji        TEXT    DEFAULT '🎫',
            enable_public_button INTEGER NOT NULL DEFAULT 0,
            public_button_text  TEXT    NOT NULL DEFAULT 'Create Public Ticket',
            public_button_emoji TEXT    DEFAULT '🌐',
            private_button_color TEXT   DEFAULT NULL,
            public_button_color TEXT    DEFAULT NULL,
            button_order        TEXT    NOT NULL DEFAULT 'private_first',
            sort_order          INTEGER NOT NULL DEFAULT 0,
            created_at          INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            UNIQUE(guild_id, channel_id)
        )
        """
    )
    await _ensure_ticket_channel_config_columns(db)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_ticket_channel_configs_guild ON ticket_channel_configs(guild_id)"
    )

    # Tickets (one row per opened ticket thread)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS tickets (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id            INTEGER NOT NULL,
            channel_id          INTEGER NOT NULL,
            thread_id           INTEGER NOT NULL UNIQUE,
            user_id             INTEGER NOT NULL,
            category_id         INTEGER DEFAULT NULL REFERENCES ticket_categories(id) ON DELETE SET NULL,
            status              TEXT    NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
            closed_by           INTEGER DEFAULT NULL,
            created_at          INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            closed_at           INTEGER DEFAULT NULL,
            claimed_by          INTEGER DEFAULT NULL,
            claimed_at          INTEGER DEFAULT NULL,
            close_reason        TEXT    DEFAULT NULL,
            initial_description TEXT    DEFAULT NULL,
            reopened_at         INTEGER DEFAULT NULL,
            reopened_by         INTEGER DEFAULT NULL,
            deleted_at          INTEGER DEFAULT NULL
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_tickets_guild_status ON tickets(guild_id, status)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_tickets_guild_user_status ON tickets(guild_id, user_id, status)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_tickets_thread ON tickets(thread_id)"
    )

    # -------------------------------------------------------------------------
    # Ticket Form System (dynamic modal routing)
    # -------------------------------------------------------------------------

    # Form steps: modal groupings per category, forming decision tree nodes
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS ticket_form_steps (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            category_id       INTEGER NOT NULL REFERENCES ticket_categories(id) ON DELETE CASCADE,
            step_number       INTEGER NOT NULL,
            title             TEXT    DEFAULT '',
            branch_rules      TEXT    DEFAULT '[]',
            default_next_step INTEGER DEFAULT NULL,
            created_at        INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            UNIQUE(category_id, step_number)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_form_steps_category ON ticket_form_steps(category_id)"
    )

    # Form questions: individual inputs within a step (max 5 per step)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS ticket_form_questions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            step_id       INTEGER NOT NULL REFERENCES ticket_form_steps(id) ON DELETE CASCADE,
            question_id   TEXT    NOT NULL,
            label         TEXT    NOT NULL,
            input_type    TEXT    NOT NULL DEFAULT 'text' CHECK (input_type IN ('text')),
            options_json  TEXT    NOT NULL DEFAULT '[]',
            placeholder   TEXT    DEFAULT '',
            style         TEXT    NOT NULL DEFAULT 'short' CHECK (style IN ('short', 'paragraph')),
            required      INTEGER NOT NULL DEFAULT 1,
            min_length    INTEGER DEFAULT NULL,
            max_length    INTEGER DEFAULT NULL,
            sort_order    INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_form_questions_step ON ticket_form_questions(step_id, sort_order)"
    )

    # Form responses: collected answers per ticket
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS ticket_form_responses (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id       INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
            question_id     TEXT    NOT NULL,
            question_label  TEXT    NOT NULL,
            answer          TEXT    NOT NULL DEFAULT '',
            step_number     INTEGER NOT NULL DEFAULT 1,
            sort_order      INTEGER NOT NULL DEFAULT 0,
            UNIQUE(ticket_id, question_id)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_form_responses_ticket ON ticket_form_responses(ticket_id)"
    )

    # Route sessions: in-progress multi-step state (persists across restarts)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS ticket_route_sessions (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id          INTEGER NOT NULL,
            user_id           INTEGER NOT NULL,
            category_id       INTEGER NOT NULL REFERENCES ticket_categories(id) ON DELETE CASCADE,
            current_step      INTEGER NOT NULL DEFAULT 1,
            collected_data    TEXT    NOT NULL DEFAULT '{}',
            interaction_token TEXT    DEFAULT NULL,
            is_public         INTEGER NOT NULL DEFAULT 0,
            created_at        INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            expires_at        INTEGER NOT NULL,
            UNIQUE(guild_id, user_id)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_route_sessions_expiry ON ticket_route_sessions(expires_at)"
    )

    # -------------------------------------------------------------------------
    # DKP (points) System
    # -------------------------------------------------------------------------

    # Current point balance per member per guild
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS dkp_balances (
            guild_id    INTEGER NOT NULL,
            pool_id     INTEGER NOT NULL DEFAULT 0,
            user_id     INTEGER NOT NULL,
            balance     INTEGER NOT NULL DEFAULT 0,
            updated_at  INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            PRIMARY KEY (guild_id, pool_id, user_id)
        )
        """
    )
    await _migrate_dkp_balances_to_pools(db)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_dkp_balances_pool_board "
        "ON dkp_balances(guild_id, pool_id, balance DESC)"
    )

    # Append-only ledger of every point change (audit trail)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS dkp_transactions (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id       INTEGER NOT NULL,
            user_id        INTEGER NOT NULL,
            amount         INTEGER NOT NULL,
            balance_after  INTEGER NOT NULL,
            reason         TEXT    NOT NULL DEFAULT '',
            actor_id       INTEGER NOT NULL,
            reverses_id    INTEGER DEFAULT NULL REFERENCES dkp_transactions(id),
            created_at     INTEGER NOT NULL DEFAULT (strftime('%s','now'))
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_dkp_transactions_member "
        "ON dkp_transactions(guild_id, user_id, created_at DESC)"
    )
    # A transaction can be undone at most once
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_dkp_transactions_reverses "
        "ON dkp_transactions(reverses_id) WHERE reverses_id IS NOT NULL"
    )

    # Ledger entries paid out by an op point back at it
    await _ensure_column(db, "dkp_transactions", "op_id", "INTEGER DEFAULT NULL")
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_dkp_transactions_op "
        "ON dkp_transactions(op_id) WHERE op_id IS NOT NULL"
    )

    # Each ledger entry belongs to one pool (0 = the guild's Main pool)
    await _ensure_column(
        db, "dkp_transactions", "pool_id", "INTEGER NOT NULL DEFAULT 0"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_dkp_transactions_pool_member "
        "ON dkp_transactions(guild_id, pool_id, user_id, created_at DESC)"
    )

    # Extra DKP pools, one per TEST sub-group. Pool 0 ("Main") is implicit
    # and has no row; AUTOINCREMENT ids start at 1 so they never collide.
    # Each pool's rules live in guild_settings under dkp.rules.<id>.
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS dkp_pools (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id         INTEGER NOT NULL,
            name             TEXT    NOT NULL,
            description      TEXT    NOT NULL DEFAULT '',
            member_role_id   INTEGER,
            officer_role_id  INTEGER,
            active           INTEGER NOT NULL DEFAULT 1,
            created_by       INTEGER NOT NULL,
            created_at       INTEGER NOT NULL DEFAULT (strftime('%s','now'))
        )
        """
    )
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_dkp_pools_name "
        "ON dkp_pools(guild_id, name COLLATE NOCASE)"
    )

    # When each scheduled DKP job (decay, allowance) last ran for a pool
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS dkp_pool_jobs (
            guild_id     INTEGER NOT NULL,
            pool_id      INTEGER NOT NULL,
            job          TEXT    NOT NULL,
            last_run_at  INTEGER NOT NULL,
            PRIMARY KEY (guild_id, pool_id, job)
        )
        """
    )

    # -------------------------------------------------------------------------
    # Ops (play sessions): ready checks, voice attendance, payouts
    # -------------------------------------------------------------------------

    # One row per op. channel_ids is a JSON list of voice channel IDs;
    # rules_json freezes the DKP rules in force when the op started.
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS ops (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id         INTEGER NOT NULL,
            name             TEXT    NOT NULL,
            leader_id        INTEGER NOT NULL,
            channel_ids      TEXT    NOT NULL,
            text_channel_id  INTEGER,
            card_message_id  INTEGER,
            status           TEXT    NOT NULL DEFAULT 'live',
            rules_json       TEXT    NOT NULL DEFAULT '{}',
            created_by       INTEGER NOT NULL,
            started_at       INTEGER NOT NULL,
            ended_at         INTEGER,
            paid_at          INTEGER,
            paid_by          INTEGER
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_ops_guild_status ON ops(guild_id, status)"
    )
    await _ensure_column(db, "ops", "pool_id", "INTEGER NOT NULL DEFAULT 0")

    # Who was in the op's voice channels, and when (one row per stint)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS op_presence (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            op_id       INTEGER NOT NULL REFERENCES ops(id),
            user_id     INTEGER NOT NULL,
            channel_id  INTEGER NOT NULL,
            joined_at   INTEGER NOT NULL,
            left_at     INTEGER
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_op_presence_op_user "
        "ON op_presence(op_id, user_id)"
    )

    # Members Discord showed playing the tracked game at any point in the op
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS op_in_game (
            op_id     INTEGER NOT NULL REFERENCES ops(id),
            user_id   INTEGER NOT NULL,
            seen_at   INTEGER NOT NULL,
            PRIMARY KEY (op_id, user_id)
        )
        """
    )

    # Ready checks posted during an op
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS op_ready_checks (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            op_id            INTEGER NOT NULL REFERENCES ops(id),
            channel_id       INTEGER NOT NULL,
            message_id       INTEGER,
            mode             TEXT    NOT NULL DEFAULT 'normal',
            amount           INTEGER NOT NULL DEFAULT 0,
            require_in_game  INTEGER NOT NULL DEFAULT 0,
            opened_by        INTEGER NOT NULL,
            opened_at        INTEGER NOT NULL,
            closes_at        INTEGER NOT NULL,
            closed           INTEGER NOT NULL DEFAULT 0,
            expected_json    TEXT    NOT NULL DEFAULT '[]'
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_op_ready_checks_op ON op_ready_checks(op_id)"
    )

    # One answer per member per ready check (first answer is final)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS op_ready_responses (
            check_id      INTEGER NOT NULL REFERENCES op_ready_checks(id),
            user_id       INTEGER NOT NULL,
            response      TEXT    NOT NULL,
            in_voice      INTEGER NOT NULL DEFAULT 0,
            in_game       INTEGER NOT NULL DEFAULT 0,
            responded_at  INTEGER NOT NULL,
            PRIMARY KEY (check_id, user_id)
        )
        """
    )

    # Squads: reusable templates, an op's squads, and who is in each
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS op_templates (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id     INTEGER NOT NULL,
            name         TEXT    NOT NULL,
            squads_json  TEXT    NOT NULL,
            created_by   INTEGER NOT NULL,
            created_at   INTEGER NOT NULL DEFAULT (strftime('%s','now'))
        )
        """
    )
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_op_templates_name "
        "ON op_templates(guild_id, name COLLATE NOCASE)"
    )
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS op_squads (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            op_id       INTEGER NOT NULL REFERENCES ops(id),
            name        TEXT    NOT NULL,
            slots       INTEGER NOT NULL,
            channel_id  INTEGER,
            position    INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    await db.execute("CREATE INDEX IF NOT EXISTS idx_op_squads_op ON op_squads(op_id)")
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS op_squad_members (
            op_id        INTEGER NOT NULL REFERENCES ops(id),
            squad_id     INTEGER NOT NULL REFERENCES op_squads(id),
            user_id      INTEGER NOT NULL,
            assigned_by  INTEGER NOT NULL,
            assigned_at  INTEGER NOT NULL,
            PRIMARY KEY (op_id, user_id)
        )
        """
    )
    # Ships: a group with named seats; members sit in one seat
    await _ensure_column(db, "op_squads", "kind", "TEXT NOT NULL DEFAULT 'squad'")
    await _ensure_column(db, "op_squads", "roles_json", "TEXT")
    await _ensure_column(db, "op_squad_members", "role", "TEXT")
    # A squad can sit on a named ship ("Alpha on Polaris")
    await _ensure_column(db, "op_squads", "ship", "TEXT")
    # Members who turned off squad DMs, per server
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS op_dm_optout (
            guild_id  INTEGER NOT NULL,
            user_id   INTEGER NOT NULL,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    # Where the op's roster card was posted, so it can be refreshed
    await _ensure_column(db, "ops", "roster_channel_id", "INTEGER")
    await _ensure_column(db, "ops", "roster_message_id", "INTEGER")

    # DKP auction house: items listed by officers, bid on with DKP.
    # pool_id 0 is the Main pool (guild-wide balance); other ids are per-group pools.
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS dkp_auctions (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id        INTEGER NOT NULL,
            pool_id         INTEGER NOT NULL DEFAULT 0,
            item_name       TEXT    NOT NULL,
            description     TEXT    NOT NULL DEFAULT '',
            image_filename  TEXT    DEFAULT NULL,
            min_bid         INTEGER NOT NULL,
            increment       INTEGER NOT NULL DEFAULT 1,
            status          TEXT    NOT NULL DEFAULT 'open',
            created_by      INTEGER NOT NULL,
            channel_id      INTEGER DEFAULT NULL,
            message_id      INTEGER DEFAULT NULL,
            created_at      INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            ends_at         INTEGER NOT NULL,
            closed_at       INTEGER DEFAULT NULL,
            closed_by       INTEGER DEFAULT NULL,
            winner_id       INTEGER DEFAULT NULL,
            final_price     INTEGER DEFAULT NULL,
            transaction_id  INTEGER DEFAULT NULL REFERENCES dkp_transactions(id)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_dkp_auctions_open "
        "ON dkp_auctions(status, ends_at)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_dkp_auctions_guild "
        "ON dkp_auctions(guild_id, status)"
    )
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS dkp_auction_bids (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            auction_id  INTEGER NOT NULL REFERENCES dkp_auctions(id),
            user_id     INTEGER NOT NULL,
            amount      INTEGER NOT NULL,
            created_at  INTEGER NOT NULL DEFAULT (strftime('%s','now'))
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_dkp_auction_bids_auction "
        "ON dkp_auction_bids(auction_id, amount DESC)"
    )
    # One Auction House panel message per guild (live list of open auctions)
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS dkp_auction_panels (
            guild_id    INTEGER PRIMARY KEY,
            channel_id  INTEGER NOT NULL,
            message_id  INTEGER NOT NULL
        )
        """
    )

    # Swappable bid modes: each auction's settings (sealed, winner rule, price
    # rule, who can bid), the session it was listed in and the op its loot
    # came from. Entries record their kind (bid, claim, need, greed, interest).
    await _ensure_column(db, "dkp_auctions", "settings_json", "TEXT DEFAULT NULL")
    await _ensure_column(db, "dkp_auctions", "session_id", "INTEGER DEFAULT NULL")
    await _ensure_column(db, "dkp_auctions", "op_id", "INTEGER DEFAULT NULL")
    await _ensure_column(db, "dkp_auction_bids", "kind", "TEXT NOT NULL DEFAULT 'bid'")
    await _ensure_column(db, "dkp_auction_bids", "note", "TEXT DEFAULT NULL")
    await _ensure_column(db, "dkp_auction_bids", "roll", "INTEGER DEFAULT NULL")
    # Auction sessions: a host picks the bid mode once for a loot night
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS dkp_auction_sessions (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id       INTEGER NOT NULL,
            pool_id        INTEGER NOT NULL DEFAULT 0,
            op_id          INTEGER DEFAULT NULL,
            channel_id     INTEGER NOT NULL,
            preset         TEXT    NOT NULL,
            settings_json  TEXT    NOT NULL,
            status         TEXT    NOT NULL DEFAULT 'open',
            started_by     INTEGER NOT NULL,
            started_at     INTEGER NOT NULL,
            ended_at       INTEGER DEFAULT NULL,
            ended_by       INTEGER DEFAULT NULL,
            message_id     INTEGER DEFAULT NULL
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_dkp_auction_sessions_open "
        "ON dkp_auction_sessions(guild_id, channel_id, status)"
    )

    # Record that the canonical schema has been applied
    await db.execute(
        "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (1, strftime('%s','now'))"
    )

    # Commit all schema changes
    await db.commit()

    logger.info("Schema initialization complete")
