"""HTTP surface for two-span shared-middle buckle workflow.

Canonical resource is ``/screen-pairs``; the same handlers are also mounted on
the shorter ``/pairs`` alias and on workflow-specific paths so the screen
board, joint fit, adjustment order and joint sign-off are reachable under the
vocabulary used by the replica-screen script.
"""
from fastapi import APIRouter, Depends, Header, Query, Response

from core.access import allow
from core.db import transaction
from domain.pairs import (
    PairAdjustForm,
    PairCreateForm,
    PairFitForm,
    PairHandoffForm,
    apply_adjustment,
    board,
    create_pair,
    get_adjustment_order,
    get_joint_handoff,
    joint_fit,
    joint_sign,
    list_adjustments,
    list_pairs,
)

router = APIRouter(tags=["Shared-middle two-span screen pairs"])


# --------------------------------------------------------------------------- #
# Registration and query
# --------------------------------------------------------------------------- #

@router.post("/screen-pairs", status_code=201)
@router.post("/pairs", status_code=201)
def register_pair(form: PairCreateForm, _user=Depends(allow("admin"))):
    with transaction() as conn:
        return create_pair(conn, form, _user["username"])


@router.get("/screen-pairs")
@router.get("/pairs")
def enumerate_pairs(_user=Depends(allow())):
    with transaction() as conn:
        return list_pairs(conn)


@router.get("/screen-pairs/{code}")
@router.get("/pairs/{code}")
@router.get("/screen-pairs/{code}/board")
@router.get("/pairs/{code}/board")
@router.get("/screen-pairs/{code}/overview")
@router.get("/pairs/{code}/overview")
@router.get("/screen-pairs/{code}/verify")
@router.get("/pairs/{code}/verify")
def pair_board(code: str, _user=Depends(allow())):
    with transaction() as conn:
        return board(conn, code)


@router.get("/screen-pairs/{code}/adjustments")
@router.get("/pairs/{code}/adjustments")
@router.get("/screen-pairs/{code}/orders")
@router.get("/pairs/{code}/orders")
def pair_orders(code: str, _user=Depends(allow())):
    with transaction() as conn:
        return list_adjustments(conn, code)


@router.get("/adjustment-orders/{order_no}")
@router.get("/peg-adjustment-orders/{order_no}")
def adjustment_order_receipt(order_no: str, _user=Depends(allow())):
    with transaction() as conn:
        return get_adjustment_order(conn, order_no)


@router.get("/joint-handoffs/{order_no}")
@router.get("/joint-handoff-orders/{order_no}")
def joint_handoff_receipt(order_no: str, _user=Depends(allow())):
    with transaction() as conn:
        return get_joint_handoff(conn, order_no)


# --------------------------------------------------------------------------- #
# One joint fit for both spans
# --------------------------------------------------------------------------- #

@router.post("/screen-pairs/{code}/fit")
@router.post("/pairs/{code}/fit")
@router.post("/screen-pairs/{code}/joint-fit")
@router.post("/pairs/{code}/joint-fit")
@router.post("/screen-pairs/{code}/plan")
@router.post("/pairs/{code}/plan")
def fit_pair(
    code: str,
    form: PairFitForm | None = None,
    _user=Depends(allow("operator", "admin")),
):
    with transaction() as conn:
        return joint_fit(conn, code, form, _user["username"])


# --------------------------------------------------------------------------- #
# Adopt the plan: move both spans together, idempotent adjustment order
# --------------------------------------------------------------------------- #

@router.post("/screen-pairs/{code}/adjust", status_code=201)
@router.post("/pairs/{code}/adjust", status_code=201)
@router.post("/screen-pairs/{code}/adopt", status_code=201)
@router.post("/pairs/{code}/adopt", status_code=201)
@router.post("/screen-pairs/{code}/move", status_code=201)
@router.post("/pairs/{code}/move", status_code=201)
@router.post("/screen-pairs/{code}/peg-adjustments", status_code=201)
@router.post("/pairs/{code}/peg-adjustments", status_code=201)
def adjust_pair(
    code: str,
    response: Response,
    form: PairAdjustForm | None = None,
    idempotency_header: str | None = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_header: str | None = Header(default=None, alias="X-Idempotency-Key"),
    idempotency_query: str | None = Query(default=None, alias="idempotency_key"),
    _user=Depends(allow("operator", "admin")),
):
    with transaction() as conn:
        payload, created = apply_adjustment(
            conn, code, form or PairAdjustForm(), _user["username"],
            idempotency_header or x_idempotency_header, idempotency_query,
        )
    # A retried adjustment that was already committed returns the original
    # order/receipt with 200 and never inserts another pair of peg layouts.
    response.status_code = 201 if created else 200
    return payload


# --------------------------------------------------------------------------- #
# Joint sign-off after both spans re-trace and pass their trial hangs
# --------------------------------------------------------------------------- #

@router.post("/screen-pairs/{code}/handoff", status_code=201)
@router.post("/pairs/{code}/handoff", status_code=201)
@router.post("/screen-pairs/{code}/joint-handoff", status_code=201)
@router.post("/pairs/{code}/joint-handoff", status_code=201)
@router.post("/screen-pairs/{code}/sign", status_code=201)
@router.post("/pairs/{code}/sign", status_code=201)
def sign_pair(
    code: str,
    response: Response,
    form: PairHandoffForm | None = None,
    idempotency_header: str | None = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_header: str | None = Header(default=None, alias="X-Idempotency-Key"),
    idempotency_query: str | None = Query(default=None, alias="idempotency_key"),
    _user=Depends(allow("admin")),
):
    with transaction() as conn:
        payload, created = joint_sign(
            conn, code, form or PairHandoffForm(), _user["username"],
            idempotency_header or x_idempotency_header, idempotency_query,
        )
    response.status_code = 201 if created else 200
    return payload
