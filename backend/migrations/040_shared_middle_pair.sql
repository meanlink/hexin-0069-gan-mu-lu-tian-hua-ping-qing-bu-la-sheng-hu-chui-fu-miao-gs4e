-- 两跨画屏共用中扣：画屏对、同一次拟合方案、调扣原单与两跨联合签发。
-- 外扣坐标与布重保持不动，只有共用中扣一个变量；一次拟合同时约束两跨预测弧垂。

CREATE TABLE screen_pairs (
    code text PRIMARY KEY,
    title text NOT NULL CHECK (length(title) BETWEEN 3 AND 60),
    left_span_code text NOT NULL UNIQUE REFERENCES painted_spans(code),
    right_span_code text NOT NULL UNIQUE REFERENCES painted_spans(code),
    outer_left_cm smallint NOT NULL CHECK (outer_left_cm BETWEEN 0 AND 250),
    outer_right_cm smallint NOT NULL CHECK (outer_right_cm BETWEEN 0 AND 250),
    middle_cm smallint NOT NULL CHECK (middle_cm BETWEEN 0 AND 250),
    created_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (outer_left_cm < middle_cm AND middle_cm < outer_right_cm),
    CHECK (middle_cm - outer_left_cm BETWEEN 80 AND 200),
    CHECK (outer_right_cm - middle_cm BETWEEN 80 AND 200)
);

CREATE TABLE pair_fit_plans (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    pair_code text NOT NULL REFERENCES screen_pairs(code),
    seq integer NOT NULL CHECK (seq >= 1),
    from_middle_cm smallint NOT NULL CHECK (from_middle_cm BETWEEN 0 AND 250),
    candidate_middle_cm smallint NOT NULL CHECK (candidate_middle_cm BETWEEN 0 AND 250),
    found boolean NOT NULL,
    left_limit_mm numeric(6,2) NOT NULL CHECK (left_limit_mm > 0),
    right_limit_mm numeric(6,2) NOT NULL CHECK (right_limit_mm > 0),
    left_predicted_mm numeric(8,4) CHECK (left_predicted_mm IS NULL OR left_predicted_mm >= 0),
    right_predicted_mm numeric(8,4) CHECK (right_predicted_mm IS NULL OR right_predicted_mm >= 0),
    sample_count smallint NOT NULL CHECK (sample_count >= 24),
    sample_digest char(64) NOT NULL,
    model_seed integer NOT NULL DEFAULT 623,
    search_rule text NOT NULL DEFAULT 'closest-to-current',
    candidates jsonb NOT NULL,
    status text NOT NULL DEFAULT 'ready'
        CHECK (status IN ('ready', 'adopted', 'void', 'no_solution')),
    created_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (pair_code, seq)
);

CREATE INDEX pair_fit_plans_pair_latest ON pair_fit_plans(pair_code, id DESC);

CREATE TABLE peg_adjustment_orders (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_no text NOT NULL UNIQUE,
    idem_key text UNIQUE,
    pair_code text NOT NULL REFERENCES screen_pairs(code),
    plan_id bigint REFERENCES pair_fit_plans(id),
    from_middle_cm smallint NOT NULL CHECK (from_middle_cm BETWEEN 0 AND 250),
    to_middle_cm smallint NOT NULL CHECK (to_middle_cm BETWEEN 0 AND 250),
    left_layout_id bigint NOT NULL UNIQUE REFERENCES peg_layouts(id),
    right_layout_id bigint NOT NULL UNIQUE REFERENCES peg_layouts(id),
    status text NOT NULL DEFAULT 'applied' CHECK (status IN ('applied', 'failed')),
    receipt jsonb NOT NULL,
    created_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX peg_adjustment_orders_pair ON peg_adjustment_orders(pair_code, id DESC);

CREATE TABLE joint_handoffs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_no text NOT NULL UNIQUE,
    idem_key text UNIQUE,
    pair_code text NOT NULL REFERENCES screen_pairs(code),
    left_layout_id bigint NOT NULL REFERENCES peg_layouts(id),
    right_layout_id bigint NOT NULL REFERENCES peg_layouts(id),
    left_sketch_ref text NOT NULL,
    right_sketch_ref text NOT NULL,
    signed_by text NOT NULL REFERENCES users(username),
    signed_at timestamptz NOT NULL DEFAULT now(),
    receipt jsonb NOT NULL
);

CREATE INDEX joint_handoffs_pair ON joint_handoffs(pair_code, id DESC);

-- 移扣后旧试挂（flatness_checks）随旧杆位版本一并作废，保留行用于核对。
ALTER TABLE flatness_checks ADD COLUMN IF NOT EXISTS voided boolean NOT NULL DEFAULT false;
ALTER TABLE flatness_checks ADD COLUMN IF NOT EXISTS voided_at timestamptz;
