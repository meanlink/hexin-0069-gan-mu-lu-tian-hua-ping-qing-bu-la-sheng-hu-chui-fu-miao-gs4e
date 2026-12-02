"""Two painted spans that share one middle buckle.

Geometry on the rail (cm)::

    outer-left buckle -- middle buckle (shared) -- outer-right buckle
          |<-- left span -->|<-- right span -->|

The outer buckle coordinates and each span's fabric weight never move.  The
only decision variable is the shared middle coordinate, so the feasibility
search fits the monotone model once and scores both spans against that same
fit.  Adoption moves both spans in one transaction; the joint sign-off only
commits after both new layouts have fresh tracelines and passing trials.
"""
from decimal import Decimal
from hashlib import sha256
import json
from uuid import uuid4

from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain.boosting import MODEL_SEED, fit_model, predict
from domain.datums import baseline
from domain.layouts import active
from domain.screens import span
from domain.training import history as training_history

SPAN_CODE_RE = r"^[A-Z][A-Z0-9-]{2,23}$"
PAIR_CODE_RE = r"^[A-Z][A-Z0-9-]{2,23}$"
KEY_RE = r"^[A-Za-z0-9._:-]{1,120}$"

PASS_SIDE_DIFF_MM = Decimal("7")


# --------------------------------------------------------------------------- #
# Forms
# --------------------------------------------------------------------------- #

class SpanSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    code: str = Field(pattern=SPAN_CODE_RE)
    setting: str = Field(default="Shared-middle replica painted span", min_length=3, max_length=60)
    fabric_g: int = Field(ge=50, le=180)
    flat_limit_mm: Decimal = Field(gt=0, le=200, decimal_places=2)


class PairCreateForm(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    code: str = Field(pattern=PAIR_CODE_RE)
    title: str = Field(min_length=3, max_length=60)
    outer_left_cm: int = Field(ge=0, le=250)
    outer_right_cm: int = Field(ge=0, le=250)
    middle_cm: int = Field(ge=0, le=250)
    left: SpanSpec | None = None
    right: SpanSpec | None = None


class PairFitForm(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    # Optional narrowing/override of the search; the normal call searches the
    # whole feasible middle range with the single shared fit.
    middle_cm: int | None = Field(default=None, ge=0, le=250)


class PairAdjustForm(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    plan_id: int | None = Field(default=None, gt=0)
    middle_cm: int | None = Field(default=None, ge=0, le=250)
    order_no: str | None = Field(
        default=None, min_length=1, max_length=80,
        validation_alias=AliasChoices(
            "order_no", "orderNo", "adjust_order_no", "adjust_no",
            "client_order_no", "request_no", "ticket_no", "biz_order_no",
        ),
    )
    idempotency_key: str | None = Field(
        default=None, min_length=1, max_length=120,
        validation_alias=AliasChoices(
            "idempotency_key", "idempotencyKey", "idem_key", "idemKey", "idem", "key",
        ),
    )


class PairHandoffForm(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    left_layout_id: int | None = Field(default=None, gt=0)
    right_layout_id: int | None = Field(default=None, gt=0)
    order_no: str | None = Field(
        default=None, min_length=1, max_length=80,
        validation_alias=AliasChoices(
            "order_no", "orderNo", "handoff_order_no", "sign_order_no",
            "client_order_no", "request_no",
        ),
    )
    idempotency_key: str | None = Field(
        default=None, min_length=1, max_length=120,
        validation_alias=AliasChoices(
            "idempotency_key", "idempotencyKey", "idem_key", "idemKey", "idem", "key",
        ),
    )


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def get_pair(conn, code, lock=False):
    row = conn.execute(
        "SELECT * FROM screen_pairs WHERE code=%s" + (" FOR UPDATE" if lock else ""),
        (code,),
    ).fetchone()
    if row is None:
        raise DomainError(404, "Shared-middle screen pair not found")
    return row


def validate_geometry(outer_left, outer_right, middle):
    if not (0 <= outer_left <= 250 and 0 <= outer_right <= 250 and 0 <= middle <= 250):
        raise DomainError(422, "Buckle coordinates must stay within the 0..250 cm rail")
    if not outer_left < middle < outer_right:
        raise DomainError(422, "The shared middle buckle must lie strictly between the two outer buckles")
    left_len = middle - outer_left
    right_len = outer_right - middle
    if not (80 <= left_len <= 200 and 80 <= right_len <= 200):
        raise DomainError(409, "Both span spacings must stay within the 80..200 cm training envelope")
    return left_len, right_len


def _keys(form, header_key=None, query_key=None):
    idem = form.idempotency_key or header_key or query_key
    order_no = form.order_no
    return (order_no.strip() if isinstance(order_no, str) and order_no.strip() else None,
            idem.strip() if isinstance(idem, str) and idem.strip() else None)


def _find_adjust_order(conn, code, order_no, idem_key):
    keys = [k for k in (order_no, idem_key) if k]
    if not keys:
        return None
    marks = ",".join("%s" for _ in keys)
    return conn.execute(
        f"""SELECT * FROM peg_adjustment_orders
            WHERE pair_code=%s AND (order_no IN ({marks}) OR idem_key IN ({marks}))
            LIMIT 1""",
        (code, *keys, *keys),
    ).fetchone()


def _find_joint_handoff(conn, code, order_no, idem_key):
    keys = [k for k in (order_no, idem_key) if k]
    if not keys:
        return None
    marks = ",".join("%s" for _ in keys)
    return conn.execute(
        f"""SELECT * FROM joint_handoffs
            WHERE pair_code=%s AND (order_no IN ({marks}) OR idem_key IN ({marks}))
            LIMIT 1""",
        (code, *keys, *keys),
    ).fetchone()


def _digest(measurements):
    return sha256(json.dumps(measurements, sort_keys=True, default=str).encode()).hexdigest()


# --------------------------------------------------------------------------- #
# Pair registration
# --------------------------------------------------------------------------- #

def _spec_from_extra(form: PairCreateForm, side: str) -> SpanSpec | None:
    nested = getattr(form, side)
    if nested is not None:
        return nested
    extra = form.model_extra or {}
    prefix = f"{side}_"
    code = extra.get(f"{prefix}span_code") or extra.get(f"{prefix}code") or extra.get(f"{side}_span")
    if not code:
        return None
    fabric = extra.get(f"{prefix}fabric_g") or extra.get(f"{prefix}fabric") or extra.get(f"{side}_fabric_g")
    limit = extra.get(f"{prefix}flat_limit_mm") or extra.get(f"{prefix}limit_mm") or extra.get(f"{side}_flat_limit_mm")
    setting = extra.get(f"{prefix}setting") or f"Shared-middle {side} span"
    if fabric is None or limit is None:
        raise DomainError(422, f"Both {side} spans need fabric_g and flat_limit_mm")
    return SpanSpec(code=code, setting=setting, fabric_g=int(fabric), flat_limit_mm=Decimal(str(limit)))


def _ensure_span(conn, spec: SpanSpec, actor: str):
    existing = span(conn, spec.code) if conn.execute(
        "SELECT 1 FROM painted_spans WHERE code=%s", (spec.code,),
    ).fetchone() else None
    if existing is not None:
        return existing
    return conn.execute(
        """INSERT INTO painted_spans (code,setting,fabric_g,flat_limit_mm)
           VALUES (%s,%s,%s,%s) RETURNING *""",
        (spec.code, spec.setting, spec.fabric_g, spec.flat_limit_mm),
    ).fetchone()


def create_pair(conn, form: PairCreateForm, actor: str):
    validate_geometry(form.outer_left_cm, form.outer_right_cm, form.middle_cm)
    left_spec = _spec_from_extra(form, "left")
    right_spec = _spec_from_extra(form, "right")
    if left_spec is None or right_spec is None:
        raise DomainError(422, "Provide both left and right span specifications (nested objects or left_*/right_* fields)")
    if left_spec.code == right_spec.code:
        raise DomainError(422, "The two spans of a shared-middle pair must have distinct codes")

    left_span_row = _ensure_span(conn, left_spec, actor)
    right_span_row = _ensure_span(conn, right_spec, actor)

    conn.execute(
        """INSERT INTO screen_pairs
           (code,title,left_span_code,right_span_code,outer_left_cm,outer_right_cm,middle_cm,created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (form.code, form.title, left_span_row["code"], right_span_row["code"],
         form.outer_left_cm, form.outer_right_cm, form.middle_cm, actor),
    )
    # Revision 1 layouts: left runs outer-left -> shared middle,
    # right runs shared middle -> outer-right.  The middle coordinate is the
    # same value in both rows by construction.
    conn.execute(
        """INSERT INTO peg_layouts (span_code,revision,left_cm,right_cm,set_by)
           VALUES (%s,1,%s,%s,%s)""",
        (left_span_row["code"], form.outer_left_cm, form.middle_cm, actor),
    )
    conn.execute(
        """INSERT INTO peg_layouts (span_code,revision,left_cm,right_cm,set_by)
           VALUES (%s,1,%s,%s,%s)""",
        (right_span_row["code"], form.middle_cm, form.outer_right_cm, actor),
    )
    return board(conn, form.code)


def list_pairs(conn):
    return conn.execute(
        """SELECT p.code,p.title,p.left_span_code,p.right_span_code,
                  p.outer_left_cm,p.outer_right_cm,p.middle_cm,p.created_by,p.created_at,
                  (SELECT f.status FROM pair_fit_plans f WHERE f.pair_code=p.code
                   ORDER BY f.id DESC LIMIT 1) AS latest_plan_status,
                  (SELECT 1 FROM joint_handoffs h WHERE h.pair_code=p.code LIMIT 1) AS joint_signed
             FROM screen_pairs p
            ORDER BY p.created_at, p.code""",
    ).fetchall()


# --------------------------------------------------------------------------- #
# Joint fit — one model, two spans, one shared middle variable
# --------------------------------------------------------------------------- #

def joint_fit(conn, code, form: PairFitForm | None, actor: str):
    pair = get_pair(conn, code)
    left = span(conn, pair["left_span_code"])
    right = span(conn, pair["right_span_code"])
    ol, or_, m0 = pair["outer_left_cm"], pair["outer_right_cm"], pair["middle_cm"]
    validate_geometry(ol, or_, m0)

    measurements = training_history(conn)
    model = fit_model(measurements)  # the single fit shared by both spans
    digest = _digest(measurements)

    wl, wr = left["fabric_g"], right["fabric_g"]
    lim_l, lim_r = left["flat_limit_mm"], right["flat_limit_mm"]

    feature_rows = []
    m_values = []
    for m in range(0, 251):
        ll, lr = m - ol, or_ - m
        if not (80 <= ll <= 200 and 80 <= lr <= 200):
            continue
        if form is not None and form.middle_cm is not None and m != form.middle_cm:
            continue
        m_values.append(m)
        feature_rows.append([ll, wl])
        feature_rows.append([lr, wr])

    scored = model.predict(feature_rows) if feature_rows else []
    candidates = []
    for idx, m in enumerate(m_values):
        pl = round(float(scored[2 * idx]), 4)
        pr = round(float(scored[2 * idx + 1]), 4)
        ll, lr = m - ol, or_ - m
        left_pass = Decimal(str(pl)) <= lim_l
        right_pass = Decimal(str(pr)) <= lim_r
        candidates.append({
            "middle_cm": m,
            "left_span_cm": ll,
            "right_span_cm": lr,
            "left_predicted_mm": pl,
            "right_predicted_mm": pr,
            "left_pass": left_pass,
            "right_pass": right_pass,
            "feasible": left_pass and right_pass,
        })

    feasible = [c for c in candidates if c["feasible"]]
    if feasible:
        chosen = min(feasible, key=lambda c: (abs(c["middle_cm"] - m0), c["middle_cm"]))
        found = True
        status = "ready"
        candidate_m = chosen["middle_cm"]
        chosen_left = chosen
        chosen_right = chosen
    else:
        found = False
        status = "no_solution"
        candidate_m = m0
        current = next((c for c in candidates if c["middle_cm"] == m0), None)
        chosen_left = current or {
            "left_predicted_mm": predict(model, m0 - ol, wl),
            "right_predicted_mm": predict(model, or_ - m0, wr),
        }
        chosen_right = chosen_left

    seq = conn.execute(
        "SELECT COALESCE(MAX(seq),0)+1 AS next_seq FROM pair_fit_plans WHERE pair_code=%s",
        (code,),
    ).fetchone()["next_seq"]

    plan = conn.execute(
        """INSERT INTO pair_fit_plans
           (pair_code,seq,from_middle_cm,candidate_middle_cm,found,
            left_limit_mm,right_limit_mm,left_predicted_mm,right_predicted_mm,
            sample_count,sample_digest,model_seed,search_rule,candidates,status,created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'closest-to-current',%s,%s,%s)
           RETURNING *""",
        (code, seq, m0, candidate_m, found, lim_l, lim_r,
         chosen_left["left_predicted_mm"], chosen_right["right_predicted_mm"],
         len(measurements), digest, MODEL_SEED, Jsonb(candidates), status, actor),
    ).fetchone()

    feasible_range = None
    if feasible:
        feasible_range = {"min_middle_cm": feasible[0]["middle_cm"],
                          "max_middle_cm": feasible[-1]["middle_cm"],
                          "count": len(feasible)}

    return {
        "plan_id": plan["id"],
        "id": plan["id"],
        "seq": seq,
        "pair_code": code,
        "found": found,
        "status": status,
        "from_middle_cm": m0,
        "current_middle_cm": m0,
        "candidate_middle_cm": candidate_m,
        "middle_cm": candidate_m,
        "new_middle_cm": candidate_m,
        "target_middle_cm": candidate_m,
        "moved_cm": candidate_m - m0,
        "search_rule": "closest-to-current",
        "feasible_range": feasible_range,
        "model": {"seed": MODEL_SEED, "sample_count": len(measurements), "sample_digest": digest,
                  "fit_count": 1},
        "left": _fit_side("left", left, ol, m0, candidate_m, wl, lim_l, candidates),
        "right": _fit_side("right", right, or_, m0, candidate_m, wr, lim_r, candidates),
        "left_predicted_mm": chosen_left["left_predicted_mm"],
        "right_predicted_mm": chosen_right["right_predicted_mm"],
        "left_limit_mm": lim_l,
        "right_limit_mm": lim_r,
        "candidates": candidates,
        "message": ("Both spans meet the sag threshold at the proposed shared middle position"
                    if found else
                    "No shared middle position keeps both predicted sags within limits; retain the current position"),
    }


def _fit_side(side, span_row, outer_cm, m0, candidate_m, fabric_g, limit, candidates):
    value_key = "left_predicted_mm" if side == "left" else "right_predicted_mm"
    current_len = m0 - outer_cm if side == "left" else outer_cm - m0
    candidate_len = candidate_m - outer_cm if side == "left" else outer_cm - candidate_m
    current = next((c for c in candidates if c["middle_cm"] == m0), None)
    proposed = next((c for c in candidates if c["middle_cm"] == candidate_m), None)
    proposed_value = (proposed or {}).get(value_key)
    return {
        "side": side,
        "span_code": span_row["code"],
        "code": span_row["code"],
        "setting": span_row["setting"],
        "fabric_g": fabric_g,
        "flat_limit_mm": limit,
        "limit_mm": limit,
        "outer_cm": outer_cm,
        "middle_cm": m0,
        "current_span_cm": current_len,
        "candidate_span_cm": candidate_len,
        "current_predicted_mm": (current or {}).get(value_key),
        "predicted_mm": proposed_value,
        "candidate_predicted_mm": proposed_value,
        "passes": bool(proposed_value is not None and Decimal(str(proposed_value)) <= limit),
    }


# --------------------------------------------------------------------------- #
# Adjustment order (调扣单) — atomic two-span move with receipt replay
# --------------------------------------------------------------------------- #

def _order_payload(order_no, idem_key, pair, plan, target, left_new, right_new,
                   left_old_id, right_old_id, voided_checks, replayed=False):
    return {
        "replayed": replayed,
        "order_no": order_no,
        "idem_key": idem_key,
        "kind": "shared_middle_adjustment",
        "pair_code": pair["code"],
        "status": "applied",
        "plan_id": plan["id"] if plan else None,
        "from_middle_cm": pair["middle_cm"],
        "to_middle_cm": target,
        "middle_cm": target,
        "new_middle_cm": target,
        "moved_cm": target - pair["middle_cm"],
        "outer_left_cm": pair["outer_left_cm"],
        "outer_right_cm": pair["outer_right_cm"],
        "left": {
            "span_code": pair["left_span_code"],
            "old_layout_id": left_old_id,
            "layout_id": left_new["id"],
            "id": left_new["id"],
            "revision": left_new["revision"],
            "left_cm": left_new["left_cm"],
            "right_cm": left_new["right_cm"],
        },
        "right": {
            "span_code": pair["right_span_code"],
            "old_layout_id": right_old_id,
            "layout_id": right_new["id"],
            "id": right_new["id"],
            "revision": right_new["revision"],
            "left_cm": right_new["left_cm"],
            "right_cm": right_new["right_cm"],
        },
        "voided_flatness_layout_ids": voided_checks,
    }


def apply_adjustment(conn, code, form: PairAdjustForm, actor: str,
                     header_key: str | None = None, query_key: str | None = None):
    order_no, idem_key = _keys(form, header_key, query_key)

    existing = _find_adjust_order(conn, code, order_no, idem_key)
    if existing is not None:
        receipt = dict(existing["receipt"])
        receipt["replayed"] = True
        return receipt, False

    pair = get_pair(conn, code, lock=True)
    # Lock both span rows in a fixed order so pair/adjust and pair/sign
    # transactions serialize on the same lock hierarchy.
    span(conn, pair["left_span_code"], lock=True)
    span(conn, pair["right_span_code"], lock=True)

    # Re-check the original order after acquiring the pair lock: a concurrent
    # identical retry may have committed while we waited on the row lock.
    existing = _find_adjust_order(conn, code, order_no, idem_key)
    if existing is not None:
        receipt = dict(existing["receipt"])
        receipt["replayed"] = True
        return receipt, False

    plan = None
    if form.plan_id is not None:
        plan = conn.execute(
            "SELECT * FROM pair_fit_plans WHERE id=%s AND pair_code=%s",
            (form.plan_id, code),
        ).fetchone()
        if plan is None:
            raise DomainError(404, "Fit plan does not belong to this screen pair")
        if plan["status"] == "no_solution" or not plan["found"]:
            raise DomainError(409, "The joint fit found no feasible middle position; the original position is retained")
        if plan["status"] == "void":
            raise DomainError(409, "This fit plan was superseded by a later adjustment; run a new joint fit")
        target = plan["candidate_middle_cm"]
        if form.middle_cm is not None and form.middle_cm != target:
            raise DomainError(409, "Requested middle position disagrees with the adopted joint-fit plan")
    elif form.middle_cm is not None:
        target = form.middle_cm
    else:
        raise DomainError(422, "Adopt a joint-fit plan via plan_id or supply middle_cm explicitly")

    validate_geometry(pair["outer_left_cm"], pair["outer_right_cm"], target)
    if target == pair["middle_cm"]:
        raise DomainError(409, "The shared middle buckle already sits at the requested position")

    left_old = active(conn, pair["left_span_code"])
    right_old = active(conn, pair["right_span_code"])

    # First-committed-wins guard against a concurrently submitted joint sign.
    signed = conn.execute(
        """SELECT l.layout_id FROM layout_handoffs l
           WHERE l.layout_id IN (%s,%s)""",
        (left_old["id"], right_old["id"]),
    ).fetchall()
    if signed:
        raise DomainError(409, "A joint sign-off was recorded first; the move is rejected and the signed position stands")
    if conn.execute("SELECT 1 FROM joint_handoffs WHERE pair_code=%s", (code,)).fetchone():
        raise DomainError(409, "This pair already has a joint sign-off; the move is rejected")

    # Move both spans together: deactivate the old revisions, insert the new
    # revisions whose shared endpoint is exactly `target`.
    conn.execute("UPDATE peg_layouts SET active=false WHERE id=%s", (left_old["id"],))
    conn.execute("UPDATE peg_layouts SET active=false WHERE id=%s", (right_old["id"],))

    left_new = conn.execute(
        """INSERT INTO peg_layouts (span_code,revision,left_cm,right_cm,set_by)
           VALUES (%s,%s,%s,%s,%s) RETURNING *""",
        (pair["left_span_code"], left_old["revision"] + 1,
         pair["outer_left_cm"], target, actor),
    ).fetchone()
    right_new = conn.execute(
        """INSERT INTO peg_layouts (span_code,revision,left_cm,right_cm,set_by)
           VALUES (%s,%s,%s,%s,%s) RETURNING *""",
        (pair["right_span_code"], right_old["revision"] + 1,
         target, pair["outer_right_cm"], actor),
    ).fetchone()

    conn.execute("UPDATE screen_pairs SET middle_cm=%s WHERE code=%s", (target, code))

    # Old plans and old trial hangs are void once the buckle has moved.
    if plan is not None:
        conn.execute(
            "UPDATE pair_fit_plans SET status='void' WHERE pair_code=%s AND id <> %s",
            (code, plan["id"]),
        )
        conn.execute(
            "UPDATE pair_fit_plans SET status='adopted' WHERE id=%s", (plan["id"],),
        )
    else:
        conn.execute(
            "UPDATE pair_fit_plans SET status='void' WHERE pair_code=%s AND status='ready'",
            (code,),
        )

    voided = [r["layout_id"] for r in conn.execute(
        """UPDATE flatness_checks SET voided=true, voided_at=now()
           WHERE layout_id IN (%s,%s) AND voided=false
           RETURNING layout_id""",
        (left_old["id"], right_old["id"]),
    ).fetchall()]

    if not order_no:
        order_no = f"ADJ-{code}-{uuid4().hex[:12].upper()}"
    if not idem_key:
        # A client-supplied business order number is itself the retry key.
        idem_key = order_no

    payload = _order_payload(
        order_no, idem_key, pair, plan, target, left_new, right_new,
        left_old["id"], right_old["id"], voided,
    )
    order_row = conn.execute(
        """INSERT INTO peg_adjustment_orders
           (order_no,idem_key,pair_code,plan_id,from_middle_cm,to_middle_cm,
            left_layout_id,right_layout_id,status,receipt,created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'applied',%s,%s)
           RETURNING id,created_at""",
        (order_no, idem_key, code, plan["id"] if plan else None,
         pair["middle_cm"], target, left_new["id"], right_new["id"],
         Jsonb(payload), actor),
    ).fetchone()
    payload["id"] = order_row["id"]
    payload["order_id"] = order_row["id"]
    payload["created_at"] = order_row["created_at"].isoformat() if order_row["created_at"] else None
    conn.execute(
        "UPDATE peg_adjustment_orders SET receipt=%s WHERE id=%s",
        (Jsonb(payload), order_row["id"]),
    )
    return payload, True


# --------------------------------------------------------------------------- #
# Joint sign-off — both fresh traces and passing trials required, one commit
# --------------------------------------------------------------------------- #

def _side_sign_evidence(conn, span_row, layout_id):
    trace_row = baseline(conn, layout_id)
    check = conn.execute(
        "SELECT * FROM flatness_checks WHERE layout_id=%s", (layout_id,),
    ).fetchone()
    if check is None:
        raise DomainError(409, f"{span_row['code']} has no trial-hang record for the current layout")
    if check["voided"]:
        raise DomainError(409, f"{span_row['code']}'s trial hang was voided by the shared buckle move; retrace and retry")
    if check["result"] != "flat_mock":
        raise DomainError(409, f"{span_row['code']}'s latest trial hang did not pass the flatness threshold")
    points = [check["quarter_mm"], check["center_mm"], check["three_quarter_mm"]]
    if max(points) > span_row["flat_limit_mm"] or abs(points[0] - points[-1]) > PASS_SIDE_DIFF_MM:
        raise DomainError(409, f"{span_row['code']}'s three readings no longer satisfy the sign-off criteria")
    if check["sketch_ref"] != trace_row["sketch_ref"]:
        raise DomainError(409, f"{span_row['code']} trial hang must reference the current layout's traceline")
    if conn.execute("SELECT 1 FROM layout_handoffs WHERE layout_id=%s", (layout_id,)).fetchone():
        raise DomainError(409, f"{span_row['code']} current layout is already signed off")
    return trace_row, check


def joint_sign(conn, code, form: PairHandoffForm, actor: str,
               header_key: str | None = None, query_key: str | None = None):
    order_no, idem_key = _keys(form, header_key, query_key)

    existing = _find_joint_handoff(conn, code, order_no, idem_key)
    if existing is not None:
        receipt = dict(existing["receipt"])
        receipt["replayed"] = True
        return receipt, False

    pair = get_pair(conn, code, lock=True)
    left_span_row = span(conn, pair["left_span_code"], lock=True)
    right_span_row = span(conn, pair["right_span_code"], lock=True)

    existing = _find_joint_handoff(conn, code, order_no, idem_key)
    if existing is not None:
        receipt = dict(existing["receipt"])
        receipt["replayed"] = True
        return receipt, False

    left_layout = active(conn, pair["left_span_code"])
    right_layout = active(conn, pair["right_span_code"])
    if form.left_layout_id is not None and form.left_layout_id != left_layout["id"]:
        raise DomainError(409, "Joint sign-off can only use the current active layout of each span")
    if form.right_layout_id is not None and form.right_layout_id != right_layout["id"]:
        raise DomainError(409, "Joint sign-off can only use the current active layout of each span")

    left_trace, left_check = _side_sign_evidence(conn, left_span_row, left_layout["id"])
    right_trace, right_check = _side_sign_evidence(conn, right_span_row, right_layout["id"])

    left_handoff = conn.execute(
        "INSERT INTO layout_handoffs (layout_id,signed_by) VALUES (%s,%s) RETURNING *",
        (left_layout["id"], actor),
    ).fetchone()
    right_handoff = conn.execute(
        "INSERT INTO layout_handoffs (layout_id,signed_by) VALUES (%s,%s) RETURNING *",
        (right_layout["id"], actor),
    ).fetchone()

    if not order_no:
        order_no = f"SIGN-{code}-{uuid4().hex[:12].upper()}"
    if not idem_key:
        idem_key = order_no

    payload = {
        "replayed": False,
        "order_no": order_no,
        "idem_key": idem_key,
        "kind": "joint_screen_handoff",
        "pair_code": code,
        "status": "signed",
        "signed_by": actor,
        "left": {
            "span_code": pair["left_span_code"],
            "layout_id": left_layout["id"],
            "revision": left_layout["revision"],
            "sketch_ref": left_trace["sketch_ref"],
            "flatness_result": left_check["result"],
            "handoff_id": left_handoff["layout_id"],
            "signed_at": left_handoff["signed_at"].isoformat() if left_handoff["signed_at"] else None,
        },
        "right": {
            "span_code": pair["right_span_code"],
            "layout_id": right_layout["id"],
            "revision": right_layout["revision"],
            "sketch_ref": right_trace["sketch_ref"],
            "flatness_result": right_check["result"],
            "handoff_id": right_handoff["layout_id"],
            "signed_at": right_handoff["signed_at"].isoformat() if right_handoff["signed_at"] else None,
        },
        "sketch_refs": {
            "left": left_trace["sketch_ref"],
            "right": right_trace["sketch_ref"],
        },
    }
    joint = conn.execute(
        """INSERT INTO joint_handoffs
           (order_no,idem_key,pair_code,left_layout_id,right_layout_id,
            left_sketch_ref,right_sketch_ref,signed_by,receipt)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id,signed_at""",
        (order_no, idem_key, code, left_layout["id"], right_layout["id"],
         left_trace["sketch_ref"], right_trace["sketch_ref"], actor, Jsonb(payload)),
    ).fetchone()
    payload["joint_handoff_id"] = joint["id"]
    payload["id"] = joint["id"]
    payload["signed_at"] = joint["signed_at"].isoformat() if joint["signed_at"] else None
    conn.execute(
        "UPDATE joint_handoffs SET receipt=%s WHERE id=%s",
        (Jsonb(payload), joint["id"]),
    )
    return payload, True


# --------------------------------------------------------------------------- #
# Verification board — both valuations and the tracelines used for signing
# --------------------------------------------------------------------------- #

def _layout_history(conn, span_code):
    return conn.execute(
        """SELECT p.id,p.revision,p.left_cm,p.right_cm,p.active,p.set_by,
                  d.sketch_ref AS trace_sketch_ref,d.left_mm AS trace_left_mm,d.right_mm AS trace_right_mm,
                  c.quarter_mm,c.center_mm,c.three_quarter_mm,c.result AS flatness_result,c.voided,c.voided_at,
                  h.signed_by,h.signed_at
             FROM peg_layouts p
             LEFT JOIN traced_datums d ON d.layout_id=p.id
             LEFT JOIN flatness_checks c ON c.layout_id=p.id
             LEFT JOIN layout_handoffs h ON h.layout_id=p.id
            WHERE p.span_code=%s ORDER BY p.revision""",
        (span_code,),
    ).fetchall()


def _side_board(conn, span_code, outer_cm, middle_cm):
    item = span(conn, span_code)
    layout = active(conn, span_code)
    trace_row = conn.execute(
        "SELECT * FROM traced_datums WHERE layout_id=%s", (layout["id"],),
    ).fetchone()
    curve_row = conn.execute(
        "SELECT * FROM sag_curves WHERE layout_id=%s", (layout["id"],),
    ).fetchone()
    check_row = conn.execute(
        "SELECT * FROM flatness_checks WHERE layout_id=%s", (layout["id"],),
    ).fetchone()
    handoff_row = conn.execute(
        "SELECT * FROM layout_handoffs WHERE layout_id=%s", (layout["id"],),
    ).fetchone()
    return {
        "span_code": item["code"],
        "code": item["code"],
        "setting": item["setting"],
        "fabric_g": item["fabric_g"],
        "flat_limit_mm": item["flat_limit_mm"],
        "limit_mm": item["flat_limit_mm"],
        "outer_cm": outer_cm,
        "middle_cm": middle_cm,
        "span_cm": abs(middle_cm - outer_cm),
        "active_layout": layout,
        "layout": layout,
        "layout_id": layout["id"],
        "revision": layout["revision"],
        "trace": trace_row,
        "baseline": trace_row,
        "sketch_ref": trace_row["sketch_ref"] if trace_row else None,
        "prediction": curve_row,
        "forecast": curve_row,
        "predicted_mm": curve_row["predicted_mm"] if curve_row else None,
        "neighboring_weights": curve_row["neighboring_weights"] if curve_row else None,
        "flatness": check_row,
        "trial": check_row,
        "trial_result": check_row["result"] if check_row else None,
        "trial_voided": bool(check_row["voided"]) if check_row else False,
        "handoff": handoff_row,
        "signed_by": handoff_row["signed_by"] if handoff_row else None,
        "signed_at": handoff_row["signed_at"] if handoff_row else None,
        "layouts": _layout_history(conn, span_code),
    }


def board(conn, code):
    pair = get_pair(conn, code)
    latest_plan = conn.execute(
        "SELECT * FROM pair_fit_plans WHERE pair_code=%s ORDER BY id DESC LIMIT 1",
        (code,),
    ).fetchone()
    latest_adjust = conn.execute(
        "SELECT * FROM peg_adjustment_orders WHERE pair_code=%s ORDER BY id DESC LIMIT 1",
        (code,),
    ).fetchone()
    latest_sign = conn.execute(
        "SELECT * FROM joint_handoffs WHERE pair_code=%s ORDER BY id DESC LIMIT 1",
        (code,),
    ).fetchone()
    left = _side_board(conn, pair["left_span_code"], pair["outer_left_cm"], pair["middle_cm"])
    right = _side_board(conn, pair["right_span_code"], pair["outer_right_cm"], pair["middle_cm"])
    return {
        "code": pair["code"],
        "pair_code": pair["code"],
        "title": pair["title"],
        "created_by": pair["created_by"],
        "created_at": pair["created_at"],
        "geometry": {
            "outer_left_cm": pair["outer_left_cm"],
            "outer_right_cm": pair["outer_right_cm"],
            "middle_cm": pair["middle_cm"],
            "shared_middle_cm": pair["middle_cm"],
            "left_span_cm": pair["middle_cm"] - pair["outer_left_cm"],
            "right_span_cm": pair["outer_right_cm"] - pair["middle_cm"],
        },
        "outer_left_cm": pair["outer_left_cm"],
        "outer_right_cm": pair["outer_right_cm"],
        "middle_cm": pair["middle_cm"],
        "left_span_code": pair["left_span_code"],
        "right_span_code": pair["right_span_code"],
        "left": left,
        "right": right,
        "spans": {"left": left, "right": right},
        "latest_plan": latest_plan,
        "fit_plan": latest_plan,
        "latest_adjustment": latest_adjust,
        "adjustment": latest_adjust,
        "latest_joint_handoff": latest_sign,
        "joint_handoff": latest_sign,
        "joint_signed": latest_sign is not None,
    }


def list_adjustments(conn, code):
    get_pair(conn, code)
    orders = conn.execute(
        "SELECT id,order_no,idem_key,pair_code,plan_id,from_middle_cm,to_middle_cm,"
        "left_layout_id,right_layout_id,status,created_by,created_at "
        "FROM peg_adjustment_orders WHERE pair_code=%s ORDER BY id",
        (code,),
    ).fetchall()
    signs = conn.execute(
        "SELECT id,order_no,idem_key,pair_code,left_layout_id,right_layout_id,"
        "left_sketch_ref,right_sketch_ref,signed_by,signed_at "
        "FROM joint_handoffs WHERE pair_code=%s ORDER BY id",
        (code,),
    ).fetchall()
    plans = conn.execute(
        "SELECT id,seq,from_middle_cm,candidate_middle_cm,found,status,created_by,created_at "
        "FROM pair_fit_plans WHERE pair_code=%s ORDER BY id",
        (code,),
    ).fetchall()
    return {"pair_code": code, "plans": plans, "adjustments": orders, "joint_handoffs": signs}


def get_adjustment_order(conn, order_no):
    row = conn.execute(
        "SELECT * FROM peg_adjustment_orders WHERE order_no=%s OR idem_key=%s",
        (order_no, order_no),
    ).fetchone()
    if row is None:
        raise DomainError(404, "Adjustment order not found")
    return row


def get_joint_handoff(conn, order_no):
    row = conn.execute(
        "SELECT * FROM joint_handoffs WHERE order_no=%s OR idem_key=%s",
        (order_no, order_no),
    ).fetchone()
    if row is None:
        raise DomainError(404, "Joint handoff order not found")
    return row
