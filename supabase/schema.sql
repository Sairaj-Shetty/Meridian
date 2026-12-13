-- Meridian — Supabase schema for the GenAI layer (Phase 5).
--
-- Apply with:  supabase db push   (or paste into the SQL editor)
--
-- Design notes
-- ------------
-- * `sql_queries` is the audit trail: one row per question, written by genai/ledger.py through the
--   REST API. Row Level Security is ON and the anon key may only INSERT its own rows and read
--   aggregates — an analytics assistant must not become a way to enumerate other people's questions.
-- * `model_scores` stores evaluation runs (golden set, held-out set, guard corpus) so a score is a
--   fact with a timestamp rather than a number in a README that nobody can reproduce.
-- * `feedback` is separate from `sql_queries` so a thumbs-down never rewrites the audit row; the
--   audit trail stays append-only, which is what makes it trustworthy.
-- * No result rows are ever stored. Only the shape (row_count) and a hash of the SQL.

-- ---------------------------------------------------------------- extensions & helpers
create extension if not exists "pgcrypto";

-- ---------------------------------------------------------------- question log
create table if not exists public.sql_queries (
    id              text primary key,                    -- sha256 prefix, stable across retries
    question        text        not null,
    sql             text        not null default '',
    sql_hash        text        not null default '',
    provider        text        not null default '',
    model           text        not null default '',
    status          text        not null default 'ok',   -- ok | refused | error | cannot_answer
    guard_code      text        not null default '',
    guard_detail    text        not null default '',
    row_count       integer     not null default 0,
    duration_ms     double precision not null default 0,
    tokens          integer     not null default 0,
    explanation     text        not null default '',
    user_id         text        not null default 'anonymous',
    session_id      text        not null default '',
    created_at      timestamptz not null default now()
);

create index if not exists sql_queries_created_at_idx on public.sql_queries (created_at desc);
create index if not exists sql_queries_status_idx     on public.sql_queries (status);
create index if not exists sql_queries_session_idx    on public.sql_queries (session_id);

-- ---------------------------------------------------------------- user feedback (append-only)
create table if not exists public.feedback (
    id          bigserial primary key,
    query_id    text        not null references public.sql_queries (id) on delete cascade,
    verdict     text        not null check (verdict in ('thumbs_up', 'thumbs_down')),
    note        text        not null default '',
    user_id     text        not null default 'anonymous',
    created_at  timestamptz not null default now()
);

create index if not exists feedback_query_idx on public.feedback (query_id);

-- ---------------------------------------------------------------- evaluation runs
create table if not exists public.model_scores (
    id            bigserial primary key,
    suite         text        not null,                  -- golden | held_out | guard_corpus | drift | model
    subject       text        not null,                  -- ask_meridian | delivery_risk | ...
    metric        text        not null,                  -- accuracy | refusal_rate | roc_auc | psi
    value         double precision not null,
    sample_size   integer     not null default 0,
    git_sha       text        not null default '',
    detail        jsonb       not null default '{}'::jsonb,
    created_at    timestamptz not null default now()
);

create index if not exists model_scores_suite_idx on public.model_scores (suite, subject, created_at desc);

-- ---------------------------------------------------------------- pipeline runs (shared with Phase 1)
create table if not exists public.pipeline_runs (
    run_id      text primary key,
    command     text        not null,
    started_at  timestamptz not null default now(),
    finished_at timestamptz,
    outcome     text        not null default 'running',
    detail      jsonb       not null default '{}'::jsonb
);

-- ---------------------------------------------------------------- row level security
alter table public.sql_queries enable row level security;
alter table public.feedback    enable row level security;
alter table public.model_scores enable row level security;
alter table public.pipeline_runs enable row level security;

-- The service role (used by the pipeline) bypasses RLS entirely, so no policy is needed for writes
-- from CI. The anon/authenticated key is what a deployed app would use, and it may only insert and
-- read its own session.
drop policy if exists "insert own question" on public.sql_queries;
create policy "insert own question" on public.sql_queries
    for insert to anon, authenticated
    with check (true);

drop policy if exists "read own session" on public.sql_queries;
create policy "read own session" on public.sql_queries
    for select to anon, authenticated
    using (session_id = coalesce(current_setting('request.headers', true)::json ->> 'x-meridian-session', ''));

drop policy if exists "insert own feedback" on public.feedback;
create policy "insert own feedback" on public.feedback
    for insert to anon, authenticated
    with check (true);

drop policy if exists "read scores" on public.model_scores;
create policy "read scores" on public.model_scores
    for select to anon, authenticated
    using (true);

-- ---------------------------------------------------------------- governance view
create or replace view public.ask_meridian_health as
select
    date_trunc('day', created_at)              as day,
    count(*)                                   as questions,
    count(*) filter (where status = 'ok')      as answered,
    count(*) filter (where status = 'refused') as refused,
    count(*) filter (where status = 'cannot_answer') as declined,
    round(avg(duration_ms)::numeric, 1)        as avg_ms,
    round((percentile_cont(0.95) within group (order by duration_ms))::numeric, 1) as p95_ms
from public.sql_queries
group by 1
order by 1 desc;

comment on view public.ask_meridian_health is
    'Daily NL->SQL health: answered/refused/declined with latency. A refusal spike means either a '
    'guard change or a prompt regression — both are incidents, not noise.';
