"""Web-platform ORM models (FRONTEND_PLAN.md §13, backend Task 08).

These tables back the first-party Next.js front-end and are owned by the Web
API v1. They live in the ``data`` database alongside the existing models but are
only written by the web surface (and, for syndication, the Discord bot).

Contains:
    GroupAdmin   - explicit web-granted admin rights on a group (§7.2 roles).
    Announcement - the announcements feature (§10); web pages are canonical.
    AuditLog     - audit trail for config/admin actions (§11, §15).

Session/OAuth-state tables from the Task 08 spec are intentionally omitted: the
Web API uses stateless JWT sessions (see ``web_api/session.py``) with a Redis
deny-list for revocation, so no server-side session table is required.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Column,
    Integer,
    String,
    Text,
    DateTime,
    Boolean,
    ForeignKey,
    Index,
    UniqueConstraint,
)
from sqlalchemy import func
from sqlalchemy.orm import relationship

from .base import Base


class GroupAdmin(Base):
    """Explicit web-granted rights on a group: exactly one ``owner`` plus any
    number of ``admin`` rows.

    The owner is the only person who may change this table's contents (add or
    remove admins) or hand the group to somebody else; admins configure
    everything else about the group. Role derivation lives in
    ``web_api/deps.resolve_group_role`` and consults this table BEFORE the
    group's Discord guild, so an owner grant always outranks a MANAGE_GUILD
    holder — who resolves to ``admin``, not ``owner`` (web86a).

    The single-owner rule is enforced in the database by a unique index over a
    virtual generated column (``owner_group_id = IF(role='owner', group_id,
    NULL)``, migration web86a) — NULLs don't collide, so N admins are fine and
    a second owner is rejected. The column is intentionally absent from this
    model: nothing reads it, and MariaDB computes it. Ownership handovers must
    therefore clear the old owner row before writing the new one.
    """

    __tablename__ = "group_admins"
    __table_args__ = (
        UniqueConstraint("group_id", "user_id", name="uix_group_admin"),
        Index("idx_group_admin_group", "group_id"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    group_id = Column(Integer, ForeignKey("groups.group_id"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    role = Column(String(16), nullable=False, default="admin")  # 'owner' | 'admin'
    granted_by = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)


class GroupEventManager(Base):
    """Group-scoped 'event manager' grant (web64a): a member the group's admins
    trust to fully manage the group's EVENTS — create/edit/delete events and
    their tasks/teams/board/prizes/Discord — WITHOUT any group-admin access
    (settings, members, subscription, config, appointing others).

    Deliberately a SEPARATE table from ``group_admins`` rather than a new
    ``role`` value: ``resolve_group_role`` collapses non-owner grants to
    ``admin`` and dozens of surfaces trust ``role in ('owner','admin')`` for
    full admin, so a stray enum value would leak admin rights. The event gates
    (``web_api/deps.is_event_manager`` + ``_assert_event_admin``) consult this
    table narrowly; ``assert_group_admin`` never does. Grants are web-only —
    the Discord bot's ``authed_users`` list is untouched.
    """

    __tablename__ = "group_event_managers"
    __table_args__ = (
        UniqueConstraint("group_id", "user_id", name="uix_group_event_manager"),
        Index("idx_group_event_manager_group", "group_id"),
        Index("idx_group_event_manager_user", "user_id"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    group_id = Column(Integer, ForeignKey("groups.group_id"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    granted_by = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)


class GroupRole(Base):
    """A named set of group permissions (web172a, suggestion #275).

    Every group gets three system roles, created lazily by
    ``db.group_roles.ensure_system_roles``: Admin, Staff and Event manager
    (``system_key`` = ``admin`` | ``staff`` | ``event_manager``). Groups may add
    their own roles beside them (``system_key`` NULL).

    ``permissions`` is a JSON list of catalog keys (``db.group_roles.PERMISSIONS``).
    On a system role NULL means "the code default", so changing a default in
    code reaches every group that never edited the role. Admin always holds the
    whole catalog whatever is stored.

    The group's owner is NOT modelled here: ownership stays the single
    ``group_admins`` owner row, and the owner holds no roles at all.
    """

    __tablename__ = "group_roles"
    __table_args__ = (
        UniqueConstraint("group_id", "system_key", name="uix_group_role_system"),
        UniqueConstraint("group_id", "name", name="uix_group_role_name"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    group_id = Column(Integer, ForeignKey("groups.group_id"), nullable=False)
    name = Column(String(64), nullable=False)
    color = Column(String(7), nullable=True)
    position = Column(Integer, nullable=False, default=0)
    system_key = Column(String(32), nullable=True)
    permissions = Column(Text, nullable=True)
    created_by = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)


class GroupRoleMember(Base):
    """One person holding one group role (web172a).

    ``user_id`` is NULL for someone added by Discord ID who has never signed in
    to the website: the bot already honours them (``authed_users``), and
    ``db.group_roles.activate_pending`` fills ``user_id`` at their first
    sign-in. Website permissions only ever count rows with a ``user_id``.

    Deliberately no foreign key onto ``groups``: the row hangs off
    ``group_roles`` (ON DELETE CASCADE), so the group purge and export find it
    once, as a grandchild, rather than twice. ``group_id`` is a plain indexed
    copy for lookups.
    """

    __tablename__ = "group_role_members"
    __table_args__ = (
        UniqueConstraint("role_id", "user_id", name="uix_group_role_member_user"),
        UniqueConstraint("role_id", "discord_id", name="uix_group_role_member_discord"),
        Index("idx_group_role_member_group_user", "group_id", "user_id"),
        Index("idx_group_role_member_group_discord", "group_id", "discord_id"),
        Index("idx_group_role_member_user", "user_id"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    role_id = Column(Integer, ForeignKey("group_roles.id", ondelete="CASCADE"), nullable=False)
    group_id = Column(Integer, nullable=False)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    discord_id = Column(String(32), nullable=True)
    granted_by = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)


class Announcement(Base):
    """Announcements feature (§10). Web pages are the canonical, SEO-indexed
    source; Discord is a syndication target."""

    __tablename__ = "announcements"
    __table_args__ = (
        Index("idx_announcement_scope", "scope_type", "group_id", "published_at"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    scope_type = Column(String(16), nullable=False, default="group")  # 'global' | 'group'
    group_id = Column(Integer, ForeignKey("groups.group_id"), nullable=True)
    author_user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    title = Column(String(200), nullable=False)
    body_md = Column(Text, nullable=False)
    cover_image_url = Column(String(512), nullable=True)
    pinned = Column(Boolean, default=False, nullable=False)
    status = Column(String(16), default="draft", nullable=False)  # draft|published|archived
    published_at = Column(DateTime, nullable=True)
    # Discord syndication refs (§10.1/§10.2), written back by the bot.
    discord_message_id = Column(String(32), nullable=True)
    discord_channel_id = Column(String(32), nullable=True)
    # Owner review for global posts (web129a): a draft waits for an approver;
    # post_to_discord is applied only on approval.
    post_to_discord = Column(Boolean, default=False, nullable=False)
    source_label = Column(String(64), nullable=True)
    reviewed_by = Column(Integer, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)


class DiscordOutbox(Base):
    """Queue of Discord messages for the bot to send (Tasks 09 + 12).

    The Web API must never open a Discord connection (§10.2). Instead it inserts
    a row here; the Discord bot drains it (see ``services/discord_outbox.py``)
    and, for announcements, writes back ``discord_message_id`` so later
    edits/deletes can sync.
    """

    __tablename__ = "discord_outbox"
    __table_args__ = (
        Index("idx_outbox_status_created", "status", "created_at"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    # message|announcement|news_post|forum_post|delete_message|dm
    # (news_post = send, then publish to the channel's followers)
    kind = Column(String(24), nullable=False, default="message")
    # A channel snowflake for every kind EXCEPT 'dm', where it holds the
    # recipient's Discord *user* id (the drain opens the DM channel itself).
    channel_id = Column(String(32), nullable=False)
    content = Column(Text, nullable=True)
    embed_json = Column(Text, nullable=True)
    # JSON list of link buttons: [{"label": ..., "url": ...}]. LINK-style
    # buttons only — they raise no interaction, so the bot needs no component
    # handler and the outbox stays a fire-and-forget queue (web96a).
    components_json = Column(Text, nullable=True)
    ref_type = Column(String(24), nullable=True)   # e.g. 'announcement'
    ref_id = Column(Integer, nullable=True)
    # pending|sending|sent|failed. `sending` is a claim taken before the row is
    # handed to Discord, so a crash mid-drain leaves evidence instead of a row
    # that looks untouched and gets posted a second time.
    status = Column(String(16), nullable=False, default="pending")
    # Write-back for sent messages; for kind='delete_message' it is instead
    # supplied up front and names the message to remove.
    discord_message_id = Column(String(32), nullable=True)
    error = Column(Text, nullable=True)
    actor_user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    processed_at = Column(DateTime, nullable=True)


class AuditLog(Base):
    """Audit trail for config/admin actions (Task 05, §11, §15)."""

    __tablename__ = "audit_log"
    __table_args__ = (
        Index("idx_audit_group_created", "group_id", "created_at"),
        # Event-scoped audit browser (web57a): the manager audit log filters one
        # event's admin actions by this column, newest-first.
        Index("idx_audit_event_created", "event_id", "created_at"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    actor_user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    group_id = Column(Integer, ForeignKey("groups.group_id"), nullable=True)
    # The web event this action happened inside, when it is event-scoped
    # (web57a). Deliberately NOT a ForeignKey: an event hard-delete must not
    # be blocked by — nor cascade away — its own durable audit trail, and
    # library/template/config actions legitimately carry NULL here.
    event_id = Column(Integer, nullable=True)
    action = Column(String(64), nullable=False)      # e.g. 'config.update'
    target = Column(String(128), nullable=True)      # e.g. 'group_configurations.notify_pets'
    before = Column(Text, nullable=True)
    after = Column(Text, nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)


class DocsPage(Base):
    """User-editable docs pages (superadmin CMS). Replaces the original static
    `.mdx` files under `apps/web/content/docs/` so docs can be added, edited,
    and deleted from `/admin/docs` without a code deploy. `body_md` is plain
    Markdown (not MDX) — rendered via the safe `react-markdown` pipeline on the
    frontend, deliberately not the JSX-executing MDX compiler, since this
    content is now editable through a web form rather than authored in a repo
    under code review."""

    __tablename__ = "docs_pages"
    __table_args__ = (
        Index("idx_docs_page_category_order", "category", "order"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    slug = Column(String(120), nullable=False, unique=True)
    title = Column(String(200), nullable=False)
    description = Column(String(300), nullable=True)
    category = Column(String(80), nullable=False, default="General")
    order = Column(Integer, nullable=False, default=100)
    body_md = Column(Text, nullable=False)
    author_user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)


class Suggestion(Base):
    """Suggestion / bug-report threads, mirrored 1:1 with Discord forum posts.

    Threads start on either side. Web-origin rows are written by the Web API
    (§10.2: it never talks to Discord) and syndicated by the core bot as a
    forum post via a ``kind='forum_post'`` outbox row, which writes back the
    thread id and flips ``status`` to 'posted'. Discord-origin rows are
    created by the webhook bot's mirror (services/suggestion_sync.py) when a
    post appears directly in a tracked forum. Replies live in
    ``suggestion_messages``.
    """

    __tablename__ = "suggestions"
    __table_args__ = (
        Index("idx_suggestion_user_created", "user_id", "created_at"),
        Index("idx_suggestion_activity", "last_activity_at"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    # Site account of the author; NULL for Discord-origin threads whose
    # author has no linked DropTracker account.
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    origin = Column(String(8), nullable=False, default="web")  # web|discord
    # Author snapshot for Discord-origin threads (display without a join).
    author_discord_id = Column(String(35), nullable=True)
    author_name = Column(String(100), nullable=True)
    type = Column(String(16), nullable=False, default="suggestion")  # suggestion|bug
    # Doubles as the Discord thread name (Discord caps thread names at 100).
    title = Column(String(100), nullable=False)
    body_md = Column(Text, nullable=False)
    status = Column(String(16), nullable=False, default="pending")  # pending|posted|failed
    # False once the Discord thread is archived, locked, or deleted.
    is_open = Column(Boolean, nullable=False, default=True)
    message_count = Column(Integer, nullable=False, default=0)
    discord_thread_id = Column(String(32), nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    last_activity_at = Column(DateTime, default=func.now(), nullable=False)


class SuggestionMessage(Base):
    """One reply on a suggestion thread, from either side of the mirror.

    ``discord_message_id`` keys the two-way sync: Discord-origin rows store
    the mirrored message's id (idempotent upserts, edit/delete tracking), and
    web-origin rows get it written back by the outbox drain after the bot
    relays them, so the mirror never re-imports the bot's relay as a new
    reply (it skips bot authors anyway).
    """

    __tablename__ = "suggestion_messages"
    __table_args__ = (
        Index("idx_suggestion_message_thread", "suggestion_id", "created_at"),
        UniqueConstraint("discord_message_id", name="uix_suggestion_message_discord"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    suggestion_id = Column(Integer, ForeignKey("suggestions.id"), nullable=False)
    author_user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    author_discord_id = Column(String(35), nullable=True)
    author_name = Column(String(100), nullable=False)
    source = Column(String(8), nullable=False)  # web|discord
    content = Column(Text, nullable=False)
    discord_message_id = Column(String(32), nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    edited_at = Column(DateTime, nullable=True)


class SiteRedirect(Base):
    """Admin-configurable URL redirects, resolved at request time by the
    front-end's Next.js middleware — no code deploy is needed to add or change
    one, which is the whole point of the feature. Same DB-table-as-CMS pattern
    as ``DocsPage``: edited through ``/admin/redirects``.

    ``source`` is a path-to-regexp pattern using the same syntax as the static
    map in the front-end's ``next.config.ts`` (e.g. ``/players/view/:id(\\d+)``).
    ``destination`` is either an internal path (``/docs``) or an absolute URL
    (``https://runelite.net``); ``:param`` tokens captured from the source are
    substituted into it. ``permanent`` selects the HTTP status: 308 when true,
    307 when false. Entries are evaluated in ``order`` (ascending); first match
    wins.
    """

    __tablename__ = "site_redirects"
    __table_args__ = (
        Index("idx_site_redirect_order", "order", "id"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    source = Column(String(512), nullable=False, unique=True)
    destination = Column(String(1024), nullable=False)
    permanent = Column(Boolean, nullable=False, default=False)
    enabled = Column(Boolean, nullable=False, default=True)
    order = Column(Integer, nullable=False, default=100)
    forward_query = Column(Boolean, nullable=False, default=True)
    note = Column(String(255), nullable=True)
    author_user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)


class PopupNotice(Base):
    """A targeted site pop-up (web118a), written by staff in /admin/notices.

    ``audience_json`` is a JSON list of rules (see ``web_api/popup_audience``),
    matched against each visitor when they load the site. A visitor who matches
    ANY rule sees the notice until they close it; nothing is fanned out per
    recipient, so "everyone" costs the same as one user.

    ``status`` is the staff-controlled lifecycle: ``draft`` (never shown),
    ``review`` (sent by a non-approver, waiting for the owner, web130a),
    ``live`` (shown inside the optional ``starts_at``/``expires_at`` window) and
    ``ended`` (stopped by hand, or a post-only notice once it went out).

    Delivery (web130a): ``show_popup`` is the targeted pop-up; ``publish_post``
    also makes a public news post (``announcement_id``), and
    ``post_to_discord`` posts it in HQ: #news (``discord_target`` 'news', needs
    the news post) or #updates ('updates', for smaller changes, web133a). ``audience_estimate`` is the matched user count
    when it was sent, kept so the list can say how far a notice reached.
    """

    __tablename__ = "popup_notices"
    __table_args__ = (
        Index("idx_popup_notice_status", "status", "starts_at"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    title = Column(String(120), nullable=False)
    body_md = Column(Text, nullable=False)
    cta_label = Column(String(40), nullable=True)
    cta_url = Column(String(512), nullable=True)
    tone = Column(String(12), nullable=False, default="info")  # info|important|success
    size = Column(String(8), nullable=False, default="md")  # sm|md|lg
    audience_json = Column(Text, nullable=False)
    status = Column(String(12), nullable=False, default="draft")  # draft|review|live|ended
    starts_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    audience_estimate = Column(Integer, nullable=True)
    created_by = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    sent_at = Column(DateTime, nullable=True)
    ended_at = Column(DateTime, nullable=True)
    show_popup = Column(Boolean, default=True, nullable=False)
    publish_post = Column(Boolean, default=False, nullable=False)
    post_to_discord = Column(Boolean, default=False, nullable=False)
    # 'news' (NULL reads as news) or 'updates': which HQ channel (web133a).
    discord_target = Column(String(12), nullable=True)
    announcement_id = Column(Integer, nullable=True)
    source_label = Column(String(64), nullable=True)
    reviewed_by = Column(Integer, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)


class PopupNoticeReceipt(Base):
    """One user's history with one pop-up notice (web118a).

    Written the first time the notice is shown (``seen_at``) and again when the
    user closes it (``dismissed_at``). A non-null ``dismissed_at`` is the only
    thing that stops a notice from coming back, and because it lives here
    rather than in the browser it holds on every device the user signs in on.
    """

    __tablename__ = "popup_notice_receipts"
    __table_args__ = (
        UniqueConstraint("notice_id", "user_id", name="uix_popup_notice_receipt"),
        Index("idx_popup_receipt_user", "user_id"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    notice_id = Column(Integer, ForeignKey("popup_notices.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    seen_at = Column(DateTime, nullable=True)
    dismissed_at = Column(DateTime, nullable=True)
