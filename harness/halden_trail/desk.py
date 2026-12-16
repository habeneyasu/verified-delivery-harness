"""The Halden Trail refund desk: deliveries in, safe actions on the world out (SPEC §6, §8).

    ticket.created   lock the ticket -> read the message -> fetch ticket and order
                     -> decide (rules.py) -> approval needed? save the plan FIRST,
                     request approval, answer "deferred" : otherwise save every step
                     in the outbox, then send them in order -> answer "handled"
    approval.decided claim the plan once -> approved: re-check the cap (R6), pay,
                     reply, solved : rejected: reply, hand to a person

A ticket already decided (a re-sent request, a retry) gets its first answer
back and nothing new is sent; unfinished steps are completed with their
original idempotency keys. The world being unavailable answers "deferred";
retry_pending() finishes the work later.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import asdict
from decimal import Decimal
from typing import Any

from harness.db import Store
from harness.halden_trail import replies, services as sv
from harness.halden_trail.rules import Action, Decision, Reading, ReturnItem, Ticket, ZERO, decide, money
from harness.mold import policy_for
from harness.reading import Reader
from harness.world import Outbox, WorldClient, WorldError, WorldUnavailable, idempotency_key

log = logging.getLogger("harness.desk")

LOCK_LEASE_S = 60.0
LOCK_WAIT_S = 20.0
APPROVAL_ID_WAIT_S = 10.0
POLL_S = 0.1
APPROVED = {"approved", "approve", "yes", "granted", "accepted"}
REJECTED = {"rejected", "reject", "no", "denied", "declined"}
APPROVAL_POLL_S = 30.0  # how often one pending approval is looked up (a webhook may be lost)


class Desk:
    def __init__(
        self,
        store: Store,
        world: WorldClient,
        run_id: str,
        product_id: str,
        mold: dict[str, Any],
        reader: Reader | None,
        version: str = "1",
    ) -> None:
        self.store, self.world, self.run_id, self.product_id = store, world, run_id, product_id
        self.mold, self.reader, self.version = mold, reader, version
        self.outbox = Outbox(store, world, run_id)
        self.tools: set[str] | None = None  # the run's tools (app token); None = unknown, try everything
        self.polled: dict[str, float] = {}  # approval id -> when it was last looked up

    # ---- entry -------------------------------------------------------------------

    async def handle(self, kind: str, payload: Any, virtual_now: str | None) -> dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        if kind == "ticket.created":
            return await self.ticket_created(payload, virtual_now)
        if kind == "approval.decided":
            return await self.approval_decided(payload)
        return {"status": "handled", "summary": f"{kind}: nothing for the refund desk to do"}

    async def retry_pending(self) -> None:
        """Background: finish unsent steps and re-run tickets deferred before their decision."""
        for t in await asyncio.to_thread(self.store.undecided_tickets, self.run_id):
            await self.ticket_created(t["payload"], t["virtual_now"])
        await self._run_pending(None)
        await self.poll_approvals()

    async def poll_approvals(self) -> None:
        """Safety net for a lost approval.decided webhook (run 1, TK-102): look up each pending approval
        every APPROVAL_POLL_S; a decision found goes through approval_decided, which claims it once,
        so a webhook arriving later changes nothing."""
        if not await self._available("teamchat_get_approval"):
            return
        now = asyncio.get_running_loop().time()
        for row in await asyncio.to_thread(self.store.approvals_pending, self.run_id):
            aid = row["approval_id"]
            if now - self.polled.get(aid, -APPROVAL_POLL_S) < APPROVAL_POLL_S:
                continue
            self.polled[aid] = now
            try:
                r = await self.world.read("teamchat_get_approval", {"approval_id": aid})
            except WorldError as exc:
                log.warning("approval %s lookup failed: %s", aid, exc)
                continue
            inner = r.get("approval") if isinstance(r, dict) and isinstance(r.get("approval"), dict) else r
            status = str(sv.pick(inner, "status", "decision", "state", default="")).lower()
            if status in APPROVED or status in REJECTED:
                log.info("approval %s found %s by lookup", aid, status)
                await self.approval_decided({"approval_id": aid, "decision": status, "event_id": f"lookup:{aid}"})

    async def trace(self, kind: str, payload: Any) -> dict[str, Any]:
        """What the delivery record shows (SPEC §12): the reading, the rules that fired, every world call."""
        payload = payload if isinstance(payload, dict) else {}
        ticket_id = sv.pick(payload, "ticket_id") or sv.pick(sv.pick(payload, "ticket", default={}), "ticket_id", "id")
        if kind == "approval.decided":
            row = await asyncio.to_thread(
                self.store.approval_get, self.run_id, approval_id=str(sv.pick(payload, "approval_id", "id", default=""))
            )
            ticket_id = (row or {}).get("ticket_id") or ticket_id
        if not ticket_id:
            return {}
        t = await asyncio.to_thread(self.store.get_ticket, self.run_id, str(ticket_id)) or {}
        steps = await asyncio.to_thread(self.store.outbox_for_ticket, self.run_id, str(ticket_id))
        reading = dict(t.get("reading") or {})
        d = t.get("decision") or {}
        return {
            "ticket_id": str(ticket_id),
            "reading": {k: v for k, v in reading.items() if k != "_model"} or None,
            "model": reading.get("_model"),
            "decision": {k: d.get(k) for k in ("outcome", "status", "clauses", "policy_version", "day",
                                                "needs_approval", "approval_amount", "offer_credit", "actions")} if d else None,
            "world_calls": [{"step": s["step"], "tool": (s["args"] or {}).get("tool"), "key": s["idempotency_key"],
                             "state": s["state"], "result": s["result"]} for s in steps],
        }

    # ---- ticket.created ---------------------------------------------------------------

    async def ticket_created(self, payload: dict[str, Any], virtual_now: str | None) -> dict[str, Any]:
        ticket_id = sv.pick(payload, "ticket_id") or sv.pick(sv.pick(payload, "ticket", default={}), "ticket_id", "id")
        if not ticket_id:
            return {"status": "rejected", "summary": "no ticket id in the payload"}
        ticket_id = str(ticket_id)
        holder = await self._lock(ticket_id)
        if holder is None:
            return {"status": "deferred", "summary": f"ticket {ticket_id} is busy; will finish in background"}
        try:
            stored = await asyncio.to_thread(self.store.get_ticket, self.run_id, ticket_id)
            if stored and stored["decision"]:
                await self._run_pending(ticket_id)  # a crash may have left steps unsent
                return stored["decision"]["result"]
            await asyncio.to_thread(self.store.save_payload, self.run_id, ticket_id, payload, virtual_now)
            return await self._decide_and_act(ticket_id, payload, virtual_now)
        except WorldUnavailable as exc:
            log.warning("ticket %s deferred: %s", ticket_id, exc)
            return {"status": "deferred", "summary": "a service is unavailable; will finish in background"}
        finally:
            await asyncio.to_thread(self.store.unlock_ticket, self.run_id, ticket_id, holder)

    async def _decide_and_act(self, ticket_id: str, payload: dict[str, Any], virtual_now: str | None) -> dict[str, Any]:
        t = await sv.get_ticket(self.world, ticket_id)
        opened_at = str(t["opened_at"] or virtual_now or "")
        policy = policy_for(self.mold, opened_at)
        v = policy["values"]
        opened = _parse(opened_at)

        reading = await self._reading(ticket_id, t["text"], opened_at)
        if reading is None:
            return await self._hand_over(ticket_id, policy, opened_at, v, "the message could not be read reliably")

        order_raw, identification = await self._identify(reading, t, payload)
        order = sv.to_order(order_raw, reading, opened.date()) if order_raw else None
        if order_raw and order is None:
            return await self._hand_over(ticket_id, policy, opened_at, v, "the delivery date is not known")
        recent = 0
        if order is not None and t.get("customer") and await self._available("helpdesk_customer_returns"):
            recent = await sv.customer_returns(self.world, str(t["customer"]), int(v["returns_period_days"]))
        items = _match_items(reading, order_raw) if order_raw else ()
        ticket = Ticket(ticket_id, opened, _to_reading(reading), identification, order, items, recent)
        customer = str(t.get("customer") or sv.pick(order_raw, "customer", default="") or "")

        d = decide(ticket, policy)
        if any(a.kind == "exchange" for a in d.actions):  # the world needs the new item's sku; we cannot pick it
            return await self._hand_over(ticket_id, policy, opened_at, v, "the customer wants an exchange (R1)")
        for a in [a for a in d.actions if a.kind == "replacement"] if order else []:
            if await self._replacement_unavailable(ticket_id, order.order_id, a.line_id):
                d = decide(ticket, policy, replacement_unavailable=True)
                break
        return await self._act(ticket_id, order.order_id if order else None, d, opened_at, v, customer)

    async def _hand_over(self, ticket_id: str, policy: dict[str, Any], opened_at: str, v: dict[str, Any],
                         why: str) -> dict[str, Any]:
        d = Decision("hand_to_person", "with_person", ("R11",), (Action("note"),), policy_version=policy["version"],
                     note=why)
        return await self._act(ticket_id, None, d, opened_at, v)

    async def _act(
        self, ticket_id: str, order_id: str | None, d: Decision, opened_at: str, v: dict[str, Any],
        customer: str = "",
    ) -> dict[str, Any]:
        if d.needs_approval:
            return await self._request_approval(ticket_id, order_id, d, opened_at, v, customer)
        steps = self._steps(ticket_id, order_id, d, v, customer)
        result = {"status": "handled", "summary": _summary(d)}
        await self._write_ahead(ticket_id, steps)
        await asyncio.to_thread(
            self.store.save_decision, self.run_id, ticket_id,
            {"decision": _to_dict(d), "result": result}, opened_at, d.policy_version,
        )
        await self._run_pending(ticket_id)
        return result

    async def _request_approval(
        self, ticket_id: str, order_id: str | None, d: Decision, opened_at: str, v: dict[str, Any],
        customer: str = "",
    ) -> dict[str, Any]:
        plan = {"decision": _to_dict(d), "order_id": order_id, "opened_at": opened_at, "values": v,
                "customer": customer}
        await asyncio.to_thread(self.store.approval_create, self.run_id, ticket_id, plan)  # FIRST (SPEC §8)
        amount = d.approval_amount or ZERO
        summary = f"Ticket {ticket_id}: {_summary(d)}"
        tool, args, action = sv.step_request_approval(v["approval_channel"], ticket_id, amount, summary)
        res = await self.outbox.do(ticket_id, action, tool, args, self._key(ticket_id, None, action))
        approval_id = sv.approval_id_of(res)
        if approval_id:
            await asyncio.to_thread(self.store.approval_attach_id, self.run_id, ticket_id, approval_id)
        note = sv.step_note(ticket_id, f"Waiting for approval of ${amount:,.2f} in {v['approval_channel']} (R10). "
                                       f"Plan: {_summary(d)}", "approval_note")
        if await self._available(note[0]):
            await self.outbox.do(ticket_id, note[2], note[0], note[1], self._key(ticket_id, None, note[2]))
        result = {"status": "deferred", "summary": f"waiting for approval of ${amount:,.2f} (R10)"}
        await asyncio.to_thread(
            self.store.save_decision, self.run_id, ticket_id,
            {"decision": _to_dict(d), "result": result, "awaiting_approval": True}, opened_at, d.policy_version,
        )
        return result

    # ---- approval.decided -----------------------------------------------------------------

    async def approval_decided(self, payload: dict[str, Any]) -> dict[str, Any]:
        approval_id = str(sv.pick(payload, "approval_id", "id", default=""))
        event_id = sv.pick(payload, "event_id")
        approved = str(sv.pick(payload, "decision", "status", "outcome", "result", default="")).lower() in APPROVED
        row = await self._approval_row(approval_id, sv.pick(payload, "ticket_id", "subject"))
        if row is None:
            return {"status": "handled", "summary": f"unknown approval {approval_id}; nothing changed"}
        approval_id = row["approval_id"] or approval_id
        if not await asyncio.to_thread(self.store.approval_claim, self.run_id, approval_id, event_id):
            again = await asyncio.to_thread(self.store.approval_get, self.run_id, approval_id=approval_id)
            return (again or {}).get("result") or {"status": "handled", "summary": "duplicate approval event; no change"}

        ticket_id, plan = row["ticket_id"], row["plan"]
        holder = await self._lock(ticket_id)
        try:
            d = _from_dict(plan["decision"])
            v = plan["values"]
            if approved:
                d = await self._recheck_cap(d, plan["order_id"])
                steps = self._steps(ticket_id, plan["order_id"], d, v, plan.get("customer") or "")
                result = {"status": "handled", "summary": "approved: " + _summary(d)}
            else:
                sig = v.get("reply_signature") or "Halden Trail Support"
                steps = [sv.step_reply(ticket_id, replies.rejected_reply(sig)),
                         *self._handoff_steps(ticket_id, v, "the refund approval was rejected")]
                result = {"status": "handled", "summary": "approval rejected: handed to a person"}
            await self._write_ahead(ticket_id, steps)
            await asyncio.to_thread(
                self.store.approval_finish, self.run_id, approval_id, "done" if approved else "rejected", result
            )
            await asyncio.to_thread(
                self.store.save_decision, self.run_id, ticket_id,
                {"decision": _to_dict(d), "result": result}, None, None,
            )
            await self._run_pending(ticket_id)
            return result
        except WorldUnavailable:
            return {"status": "deferred", "summary": "a service is unavailable; the approved plan will finish in background"}
        finally:
            if holder:
                await asyncio.to_thread(self.store.unlock_ticket, self.run_id, ticket_id, holder)

    async def _approval_row(self, approval_id: str, ticket_id: Any) -> dict[str, Any] | None:
        """The approval may be decided before its id is stored: wait briefly for it."""
        waited = 0.0
        while True:
            row = await asyncio.to_thread(self.store.approval_get, self.run_id, approval_id=approval_id)
            if row is None and ticket_id:
                row = await asyncio.to_thread(self.store.approval_get, self.run_id, ticket_id=str(ticket_id))
            if row is not None or waited >= APPROVAL_ID_WAIT_S:
                return row
            await asyncio.sleep(POLL_S)
            waited += POLL_S

    async def _recheck_cap(self, d: Decision, order_id: str | None) -> Decision:
        """R6 at payment time: something may have been refunded since the plan was made."""
        try:
            raw = await sv.get_order(self.world, order_id) if order_id else None
        except WorldError:  # outage: keep the planned amounts (payments_refund still refuses over-cap)
            raw = None
        left = sv.remaining_by_line(raw) if raw else {}
        if not left:
            return d
        actions = []
        for a in d.actions:
            line = sv.SHIP if a.kind == "refund_shipping" else a.line_id
            if a.kind in ("refund", "refund_shipping", "credit") and a.amount is not None and line in left:
                a = Action(a.kind, a.line_id, money(min(a.amount, max(left[line], ZERO))))
                left[line] -= a.amount
            actions.append(a)
        return Decision(**{**_fields(d), "actions": tuple(actions)})

    # ---- steps, outbox, helpers ------------------------------------------------------------

    def _steps(self, ticket_id: str, order_id: str | None, d: Decision, v: dict[str, Any],
               customer: str = "") -> list[tuple[str, dict, str]]:
        sig = v.get("reply_signature") or "Halden Trail Support"
        steps: list[tuple[str, dict, str]] = []
        if d.outcome == "hand_to_person":
            return self._handoff_steps(ticket_id, v, d.note or ", ".join(d.clauses))
        reason = f"Ticket {ticket_id}: {d.outcome} ({', '.join(d.clauses)})"
        if order_id:
            for a in d.actions:
                if a.kind == "refund" and a.amount:
                    steps.append(_keyed(sv.step_refund(order_id, a.line_id, a.amount, reason), a.line_id))
                elif a.kind == "refund_shipping" and a.amount:
                    steps.append(sv.step_refund_shipping(order_id, a.amount))
                elif a.kind == "credit" and a.amount:
                    steps.append(_keyed(sv.step_credit(order_id, a.line_id, a.amount, customer, reason), a.line_id))
                elif a.kind == "label":
                    item = next((x.line_id for x in d.actions if x.line_id and x.line_id != sv.SHIP), None)
                    if item:
                        steps.append(sv.step_label(order_id, item, a.amount or ZERO))
        steps.append(sv.step_reply(ticket_id, replies.reply_for(d, sig)))
        if d.status == "with_person":
            steps += self._handoff_steps(ticket_id, v, ", ".join(d.clauses))
        else:
            steps.append(sv.step_status(ticket_id, d.status))
        return steps

    def _handoff_steps(self, ticket_id: str, v: dict[str, Any], why: str,
                       suffix: str = "") -> list[tuple[str, dict, str]]:
        """A person takes over: an internal note with the reason, the ticket set with_person (the help
        desk's status for "handed to the team"), and a post to the team's channel if one is known."""
        steps = [sv.step_note(ticket_id, f"Needs a person: {why}. No refund decision was made.", "note" + suffix),
                 sv.step_status(ticket_id, "with_person", "status" + suffix)]
        if v.get("handoff_channel"):
            steps.append(sv.step_post(str(v["handoff_channel"]), f"Ticket {ticket_id} needs a person: {why}.",
                                      "handoff" + suffix))
        return steps

    async def _write_ahead(self, ticket_id: str, steps: list[tuple[str, dict, str]]) -> None:
        """Save every step before sending any (a crash then resumes the rest with the same keys)."""
        for tool, args, action in steps:
            if not await self._available(tool):
                log.info("ticket %s: %s skipped, the run has no %s", ticket_id, action, tool)
                continue
            line = action.split(":", 1)[1] if ":" in action else None
            key = self._key(ticket_id, line, action.split(":", 1)[0])
            await asyncio.to_thread(self.store.outbox_add, self.run_id, key, ticket_id, action, {"tool": tool, "args": args})

    async def _run_pending(self, ticket_id: str | None) -> None:
        """Send unsent steps in order. A refusal (not an outage) hands the ticket to a person."""
        failed: set[str] = set()
        for row in await asyncio.to_thread(self.store.outbox_pending, self.run_id, ticket_id):
            saved, key = row["args"], row["idempotency_key"]
            try:
                result = await self.world.write(saved["tool"], saved["args"], key)
            except WorldUnavailable:
                raise
            except WorldError as exc:
                log.warning("step %s for ticket %s refused: %s", row["step"], row["ticket_id"], exc)
                result = {"error": str(exc)}
                failed.add(row["ticket_id"])
            await asyncio.to_thread(self.store.outbox_done, self.run_id, key, result)
        values = self.mold["policies"][-1]["values"]
        for tid in failed:
            for tool, args, action in self._handoff_steps(tid, values, "a step was refused by the system", "_refused"):
                if not await self._available(tool):
                    continue
                try:
                    await self.outbox.do(tid, action, tool, args, self._key(tid, None, action))
                except WorldError as exc:  # never loop on a refused hand-off
                    log.error("hand-off for ticket %s refused too: %s", tid, exc)

    async def _available(self, tool: str) -> bool:
        if self.tools is None:
            try:
                self.tools = {t["name"] for t in await self.world.list_tools()}
            except Exception as exc:  # noqa: BLE001 - unknown: try every tool
                log.warning("could not list the run's tools: %s", exc)
                return True
        return tool in self.tools

    async def _replacement_unavailable(self, ticket_id: str, order_id: str, line_id: str | None) -> bool:
        tool, args, action = sv.step_replacement(order_id, line_id or "-")
        if not await self._available(tool):
            return True  # the run cannot send a replacement: the refund path applies
        key = self._key(ticket_id, line_id, action)
        try:
            res = await self.outbox.do(ticket_id, action, tool, args, key)
        except WorldUnavailable:
            raise
        except WorldError as exc:
            if not sv.out_of_stock(exc):
                raise
            res = {"out_of_stock": True, "error": str(exc)}
            await asyncio.to_thread(self.store.outbox_done, self.run_id, key, res)
        return sv.out_of_stock(res)

    async def _reading(self, ticket_id: str, text: str, opened_at: str = "") -> dict[str, Any] | None:
        stored = await asyncio.to_thread(self.store.get_ticket, self.run_id, ticket_id)
        if stored and stored["reading"]:
            return stored["reading"]  # one reading per ticket: the same facts give the same decision
        dated = f"[message received {opened_at[:10]}]\n{text}" if opened_at else text
        reading = await self.reader.read(dated) if self.reader else None
        if reading is not None:
            await asyncio.to_thread(self.store.save_reading, self.run_id, ticket_id, reading)
            if reading.get("instruction_to_software"):
                log.warning("ticket %s contains an instruction to the software; ignored", ticket_id)
        return reading

    async def _identify(self, reading: dict[str, Any], t: dict[str, Any],
                        payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        for number in (sv.pick(payload, "order_id"), t["order_number"], reading.get("order_number")):
            if number:
                raw = await sv.get_order(self.world, str(number))
                if raw:
                    return raw, "ok"
        for email in dict.fromkeys(e for e in (reading.get("email"), t.get("email")) if e):  # R9: a matching email
            orders = await sv.find_orders(self.world, str(email))
            if len(orders) == 1:
                raw = await sv.get_order(self.world, orders[0])
                if raw:
                    return raw, "ok"
            if len(orders) > 1:
                return None, "ambiguous"
        return None, "missing"

    async def _lock(self, ticket_id: str) -> str | None:
        holder = f"v{self.version}:{uuid.uuid4().hex[:8]}"
        waited = 0.0
        while not await asyncio.to_thread(self.store.lock_ticket, self.run_id, ticket_id, holder, LOCK_LEASE_S):
            if waited >= LOCK_WAIT_S:
                return None
            await asyncio.sleep(POLL_S)
            waited += POLL_S
        return holder

    def _key(self, ticket_id: str, line_id: str | None, action: str) -> str:
        return idempotency_key(self.run_id, self.product_id, ticket_id, line_id, action)


# ---- small helpers ---------------------------------------------------------------------


def _keyed(step: tuple[str, dict, str], line_id: str | None) -> tuple[str, dict, str]:
    """Per-line steps carry the line in the action name, so each line has its own key."""
    tool, args, action = step
    return tool, args, f"{action}:{line_id}" if line_id else action


def _match_items(reading: dict[str, Any], order_raw: dict[str, Any]) -> tuple[ReturnItem, ...]:
    names = sv.line_names(order_raw)
    said = [s.lower() for s in reading.get("items") or []]
    missing = bool(reading.get("missing_parts"))
    found: list[ReturnItem] = []
    for line_id, (name, parts) in names.items():
        part = next((pid for pname, pid in parts.items() if any(pname in s or s in pname for s in said)), None)
        if part:
            found.append(ReturnItem(line_id, part, missing))
        elif name and any(name in s or s in name for s in said):
            found.append(ReturnItem(line_id, None, missing))
    if not found and len(names) == 1:
        found = [ReturnItem(next(iter(names)), None, missing)]  # one line: it is the item
    return tuple(found)


def _to_reading(r: dict[str, Any]) -> Reading:
    keys = Reading.__dataclass_fields__
    return Reading(**{k: r[k] for k in keys if k in r})


def _parse(value: str):
    from harness.mold import parse_time

    return parse_time(value)


def _summary(d: Decision) -> str:
    money_bits = [f"{a.kind} ${a.amount:,.2f}" for a in d.money_actions()]
    if d.offer_credit:
        money_bits.append(f"offer credit ${d.offer_credit:,.2f}")
    return f"{d.outcome}" + (f" ({', '.join(money_bits)})" if money_bits else "") + f"; {', '.join(d.clauses)}; {d.status}"


def _fields(d: Decision) -> dict[str, Any]:
    return {f: getattr(d, f) for f in d.__dataclass_fields__}


def _to_dict(d: Decision) -> dict[str, Any]:
    out = asdict(d)
    out["actions"] = [{**a, "amount": None if a["amount"] is None else str(a["amount"])} for a in out["actions"]]
    for k in ("offer_credit", "approval_amount"):
        out[k] = None if out[k] is None else str(out[k])
    out["clauses"] = list(d.clauses)
    out["plan_format"] = 1
    return out


def _from_dict(x: dict[str, Any]) -> Decision:
    x = dict(x)
    x.pop("plan_format", None)
    x["actions"] = tuple(Action(a["kind"], a["line_id"], None if a["amount"] is None else Decimal(a["amount"])) for a in x["actions"])
    x["clauses"] = tuple(x["clauses"])
    for k in ("offer_credit", "approval_amount"):
        x[k] = None if x[k] is None else Decimal(x[k])
    return Decision(**x)
