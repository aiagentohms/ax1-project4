-- 실행 하나에 한 줄. 지금 상태만 담는다.
CREATE TABLE IF NOT EXISTS runs (
    run_id     uuid PRIMARY KEY,            -- LangGraph thread_id로도 쓴다
    event_id   text NOT NULL UNIQUE,        -- 밖에서 들어온 이벤트 ID. 두 번 오면 막는다 (T4)
    meeting_id text NOT NULL,
    status     text NOT NULL CHECK (status IN (
        'RECEIVED', 'VALIDATED', 'PLANNED', 'WAITING_APPROVAL', 'EXECUTING', 'SUCCEEDED',
        'REJECTED', 'FAILED', 'COMPENSATING', 'COMPENSATED', 'MANUAL_REQUIRED'
    )),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- 승인할 수 있는 사람의 Slack 사용자 ID (T5)
ALTER TABLE runs ADD COLUMN IF NOT EXISTS approver_id text;

-- 일어난 일을 순서대로 쌓는다. 추가만 한다.
CREATE TABLE IF NOT EXISTS audit_logs (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    run_id      uuid REFERENCES runs,       -- 없는 실행에 대한 요청이면 비어 있다
    event_id    text,
    action      text NOT NULL,              -- received, node, approval, error ...
    node        text,
    from_status text,
    to_status   text,
    actor       text,                       -- 승인자
    attempt     integer,
    duration_ms integer,
    error       text,
    detail      jsonb NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS audit_logs_run_id_idx ON audit_logs (run_id, id);

-- 외부 서비스에 만드는 것 하나에 한 줄. 요청을 보내기 전에 먼저 적는다.
CREATE TABLE IF NOT EXISTS external_items (
    service     text NOT NULL,              -- notion, calendar, slack
    item_key    text NOT NULL,              -- 실행 ID:번호. 외부 서비스에도 적어 두고 조회에 쓴다
    run_id      uuid NOT NULL REFERENCES runs,
    status      text NOT NULL DEFAULT '예정' CHECK (status IN ('예정', '생성됨', '되돌림')),
    external_id text,                       -- 외부 서비스가 준 ID
    payload     jsonb NOT NULL,             -- 우리가 쓴 값. 되돌리기 전에 지금 값과 비교한다
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (service, item_key),
    CHECK (status = '예정' OR external_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS external_items_run_id_idx ON external_items (run_id);

CREATE OR REPLACE FUNCTION forbid_audit_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs는 추가만 할 수 있습니다';
END $$;

CREATE OR REPLACE TRIGGER audit_logs_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_logs
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_change();
