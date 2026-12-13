"""Deterministic Pump.fun 6h paper-replay bot (agent-fun/replay/v2).

Shipped strategy (PARAMS mode "rev"): mean reversion on strong curves. A coin
is bought when its price sits 25-42% below its ~2500-slot high, the curve
still holds at least 15 SOL of real reserve (at least 12 SOL at the high),
the dip has stabilized (price flat over the last 30 slots, high at least 60
slots old, at least 3 distinct buyers in the last 90 slots, buyers stepping
in over the last 6 trades), and the creator has not just sold. Entries are
0.15 SOL tranches, added only while price stays within 5% of the first entry
price, up to 0.6 SOL and at most 3% of the entry-time real reserve. Exits:
take profit at +35% liquidation value, a trailing stop (arms at +18%, exits
on an 11-point give-back), a recovery exit when price retraces 70% of the
gap to the entry high, a -10% stop, creator-dump and big-sell exits, a
700-slot hold limit and a staleness exit. An adaptive brake halves size after
a losing streak and pauses new entries when recent round trips bleed.

Guardrail pacing: the run needs a >=0.01 SOL round trip on >=20 distinct
coins. Credited round trips are tracked against elapsed block time; when
behind pace, small probe round trips (buy, then sell on the next batch)
close the gap. New buys stop at 5h40m elapsed and everything is sold by
5h50m. All math is integer lamports; candidate order is sorted; no
randomness and no wall clock (elapsed time comes from event block_time).
The module also carries momentum and launch-sniper signal functions behind
the same core; the shipped parameters select the reversion mode.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAM = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000
PRICE_SCALE = 10**18

PARAMS = {
    "mode": "rev",
    "window_s": 21600,
    # --- reversion (final tuned parameters)
    "rev_high_window": 2500,
    "rev_dd_min": 2500,
    "rev_dd_max": 4200,
    "rev_rq_min": 3_000_000_000,
    "rev_strong_rq": 15_000_000_000,
    "rev_tranche": 150_000_000,
    "rev_max_pos": 600_000_000,
    "rev_pos_rq_bps": 300,
    "rev_weak_tranche": 30_000_000,
    "rev_weak_max_pos": 60_000_000,
    "rev_weak_dd_min": 2000,
    "rev_weak_dd_max": 6000,
    "rev_weak_rq_min": 1_200_000_000,
    "rev_max_weak_open": 0,
    "rev_tp": 3500,
    "rev_sl": -1000,
    "rev_hi_rq_min": 12_000_000_000,
    "rev_trail_arm": 1800,
    "rev_trail_give": 1100,
    "rev_recover_bps": 7000,
    "rev_add_min_net": -100000,
    "rev_stab_bps": -300,
    "rev_since_hi_min": 60,
    "rev_buyers90_min": 3,
    "rev_max_hold": 700,
    "rev_weak_max_hold": 250,
    "rev_add_band": 500,  # add while price within 5% of first entry price
    "rev_min_age": 150,
    "rev_buy_slip": 500,
    "rev_sell_slip": 3000,
    # --- momentum
    "mom_window": 30,
    "mom_min_net": 800_000_000,
    "mom_min_buys": 3,
    "mom_min_buyers": 5,
    "mom_up_min": 500,
    "mom_up_max": 15000,
    "mom_near_high": 9500,
    "mom_rq_min": 2_000_000_000,
    "mom_rq_max": 60_000_000_000,
    "mom_min_age": 400,
    "mom_initial": 60_000_000,
    "mom_add": 150_000_000,
    "mom_stake": 1_200_000_000,
    "mom_sl": -1800,
    "mom_trail_arm": 600,
    "mom_trail_give": 2500,  # exit if value <= peak_value * (1 - give/10000)... see code
    "mom_max_hold": 1500,
    "mom_time_stop": 700,
    "mom_buy_slip": 1500,
    # --- sniper
    "snipe_max_age": 12,
    "snipe_stake": 100_000_000,
    "snipe_min_buy": 8_000_000,
    "snipe_rq_min": 400_000_000,
    "snipe_rq_max": 30_000_000_000,
    "snipe_dev_max": 2_500_000_000,
    "snipe_max_buyers": 3,
    "snipe_max_runup": 25000,
    "snipe_tp1": 2000,
    "snipe_tp": 4500,
    "snipe_sl": -1500,
    "snipe_max_hold": 400,
    "snipe_buy_slip": 2500,
    # --- common
    "cooldown": 300,
    "max_entries": 2,
    "stale": 300,
    "dump_exit_bps": 2000,
    "brake_half": -500_000_000,
    "brake_off": -1_100_000_000,
    "adapt_half": -150_000_000,
    "adapt_pause": -300_000_000,
    "adapt_pause_slots": 1500,
    "snipe_trail_arm": 2500,
    "snipe_trail_give": 1200,
    "probe_size": 15_000_000,
    "no_buy_after": 20400,
    "probe_until": 20850,
    "exit_all_at": 21000,
}


def price_x(vq, vt):
    return (vq * PRICE_SCALE) // vt if vt > 0 else 0


def fee_of(amount, bps):
    return (amount * bps + BPS - 1) // BPS


def sell_proceeds(t, vq, vt, pb=95, cb=30):
    q = (t * vq) // (vt + t)
    return q - fee_of(q, pb) - fee_of(q, cb)


def offset_reserves(rec, off_q, off_t):
    vq, vt, rq, rt = rec
    num, den = 1, 1
    if off_t > rt:
        num, den = rt, off_t
    if off_q < 0 and rq * den < num * (-off_q):
        num, den = rq, -off_q

    def scale(x):
        if num == den:
            return x
        return (x * num) // den if x >= 0 else -((-x * num) // den)

    q, t = scale(off_q), scale(off_t)
    return (vq + q, vt - t, rq + q, rt - t)


class Tape:
    __slots__ = ("creator", "created_slot", "launch_px", "trades", "peak_px", "peak_rq",
                 "last_slot", "creator_sold_slot", "creator_sold_q", "creator_bought_q",
                 "dev_buy_create_slot", "rec", "n_trades", "buyers_all", "complete")

    def __init__(self, creator, slot, vq, vt, rt):
        self.creator = creator
        self.created_slot = slot
        self.launch_px = price_x(vq, vt)
        self.trades = deque(maxlen=3000)
        self.peak_px = self.launch_px
        self.peak_rq = 0
        self.last_slot = slot
        self.creator_sold_slot = -1
        self.creator_sold_q = 0
        self.creator_bought_q = 0
        self.dev_buy_create_slot = 0
        self.rec = (vq, vt, 0, rt)
        self.n_trades = 0
        self.buyers_all = set()
        self.complete = False


def window_stats(tape, slot, width):
    buy_q = sell_q = 0
    nb = ns = 0
    buyers = {}
    max_sell = 0
    first_px = None
    last_px = None
    hi_px = 0
    net_old = net_new = 0
    mid = slot - width // 2
    for (s, is_buy, q, user, px) in tape.trades:
        if s <= slot - width:
            continue
        if first_px is None:
            first_px = px
        last_px = px
        if px > hi_px:
            hi_px = px
        if is_buy:
            buy_q += q
            nb += 1
            buyers[user] = buyers.get(user, 0) + q
            if s > mid:
                net_new += q
            else:
                net_old += q
        else:
            sell_q += q
            ns += 1
            if q > max_sell:
                max_sell = q
            if s > mid:
                net_new -= q
            else:
                net_old -= q
    if nb + ns == 0:
        return None
    dom = 0
    for v in buyers.values():
        if v > dom:
            dom = v
    return {
        "buy_q": buy_q, "sell_q": sell_q, "nb": nb, "ns": ns, "net": buy_q - sell_q,
        "buyers": len(buyers), "dom": dom, "max_sell": max_sell,
        "chg": (last_px * BPS // first_px - BPS) if first_px else 0,
        "hi_px": hi_px, "last_px": last_px, "net_old": net_old, "net_new": net_new,
    }


def high_over(tape, slot, width):
    hi = 0
    hi_rq = 0
    for (s, is_buy, q, user, px) in tape.trades:
        if s <= slot - width:
            continue
        if px > hi:
            hi = px
    return hi


def high_rq_over(tape, slot, width):
    """(high price, real SOL reserve at that high, slot of high) over the window."""
    hi = 0
    hi_rq = 0
    hi_slot = slot
    rq_run = 0
    for (s, is_buy, q, user, px) in tape.trades:
        rq_run += q if is_buy else -q
        if s <= slot - width:
            continue
        if px > hi:
            hi = px
            hi_rq = rq_run
            hi_slot = s
    return hi, hi_rq, hi_slot


def px_ago(tape, slot, width):
    """Price of the last trade at or before slot-width (0 if none)."""
    px = 0
    for (s, _b, _q, _u, p) in tape.trades:
        if s > slot - width:
            break
        px = p
    return px


def make_on_batch(params=None):
    P = dict(PARAMS)
    if params:
        P.update(params)
    tapes = {}
    entries = {}  # mint -> count of entries taken
    cool_until = {}
    pos_info = {}  # mint -> dict(entry_slot, entry_px, entry_high, committed, peak_val, tp_stage, kind, weak, last_add_slot)
    bought = {}
    credited = set()
    was_held = set()
    offsets = {}
    probe_state = {}  # mint -> 'buying' | 'selling'
    flows = {}  # mint -> cash flow of current round trip (lamports)
    recent_rt = deque(maxlen=8)  # pnl of last main round trips
    pause_until = [-1]
    first_bt = [None]
    first_slot = [None]
    start_cash = [None]

    def eff_reserves(mint):
        tape = tapes.get(mint)
        if tape is None:
            return None
        off = offsets.get(mint, (0, 0))
        return offset_reserves(tape.rec, off[0], off[1])

    def close_value(mint, tokens, tx_fee):
        eff = eff_reserves(mint)
        if eff is None or tokens <= 0:
            return 0
        return sell_proceeds(tokens, eff[0], eff[1]) - tx_fee

    def on_batch(state, batch):
        slot = state.slot
        tx_fee = state.tx_fee_lamports()
        if start_cash[0] is None:
            start_cash[0] = state.cash
        bt = None
        for e in batch["events"]:
            if e.get("block_time") is not None:
                bt = int(e["block_time"])
                break
        if first_slot[0] is None:
            first_slot[0] = slot
            first_bt[0] = bt
        elapsed = (bt - first_bt[0]) if (bt is not None and first_bt[0] is not None) else (slot - first_slot[0]) * 214 // 1000
        window = P["window_s"]

        # fills -> offsets / bookkeeping
        for f in batch["fills"]:
            mint = f["mint"]
            if f["status"] != "filled":
                if mint in probe_state and probe_state[mint] == "buying" and mint not in state.positions:
                    probe_state.pop(mint, None)
                continue
            off = offsets.setdefault(mint, [0, 0])
            if f["side"] == "buy":
                paid = int(f["quote_lamports"])
                off[0] += paid - int(f["fee_lamports"])
                off[1] += int(f["token_amount"])
                bought[mint] = bought.get(mint, 0) + paid
                flows[mint] = flows.get(mint, 0) - paid - int(f["tx_fee_lamports"])
                if mint in probe_state:
                    probe_state[mint] = "selling"
            else:
                if not f["client_id"].startswith("_writeoff"):
                    off[0] -= int(f["quote_lamports"]) + int(f["fee_lamports"])
                    off[1] -= int(f["token_amount"])
                flows[mint] = flows.get(mint, 0) + int(f["quote_lamports"]) - int(f["tx_fee_lamports"])
                if mint in probe_state and mint not in state.positions:
                    probe_state.pop(mint, None)
        for mint in list(state.positions):
            was_held.add(mint)
        for mint in list(was_held):
            if mint not in state.positions:
                if mint not in credited and bought.get(mint, 0) >= 10_000_000:
                    credited.add(mint)
                if mint in pos_info:
                    info0 = pos_info.pop(mint)
                    cool_until[mint] = slot + P["cooldown"]
                    bought[mint] = 0
                    if info0["kind"] != "probe":
                        recent_rt.append(flows.get(mint, 0))
                        if len(recent_rt) >= 4 and sum(recent_rt) <= P["adapt_pause"]:
                            pause_until[0] = slot + P["adapt_pause_slots"]
                    flows[mint] = 0

        # events -> tapes
        traded_now = []
        dump_now = set()
        creator_sold_now = set()
        for e in batch["events"]:
            mint = e["mint"]
            kind = e["event"]
            if kind == "CreateEvent":
                tapes[mint] = Tape(e.get("creator", ""), slot, int(e["virtual_quote_reserves"]),
                                   int(e["virtual_token_reserves"]), int(e["real_token_reserves"]))
            elif kind == "TradeEvent":
                tape = tapes.get(mint)
                if tape is None:
                    continue
                vq = int(e["virtual_quote_reserves"]); vt = int(e["virtual_token_reserves"])
                rq = int(e["real_quote_reserves"]); rt = int(e["real_token_reserves"])
                q = int(e["quote_amount"]); user = e.get("user", "")
                is_buy = bool(e["is_buy"])
                px = price_x(vq, vt)
                tape.trades.append((slot, is_buy, q, user, px))
                tape.rec = (vq, vt, rq, rt)
                tape.last_slot = slot
                tape.n_trades += 1
                if px > tape.peak_px:
                    tape.peak_px = px
                if rq > tape.peak_rq:
                    tape.peak_rq = rq
                if is_buy:
                    tape.buyers_all.add(user)
                if user == tape.creator:
                    if is_buy:
                        tape.creator_bought_q += q
                        if slot == tape.created_slot:
                            tape.dev_buy_create_slot += q
                    else:
                        tape.creator_sold_slot = slot
                        tape.creator_sold_q += q
                        creator_sold_now.add(mint)
                if not is_buy and rq > 0 and q * BPS >= rq * P["dump_exit_bps"]:
                    dump_now.add(mint)
                traded_now.append(mint)
            elif kind == "CompleteEvent":
                tape = tapes.get(mint)
                if tape is not None:
                    tape.complete = True

        orders = []
        max_orders = state.hello["caps"]["max_orders_per_batch"]
        pending_sell = {}
        pending_buy_mints = set()
        for p in state.pending.values():
            if p.order["side"] == "sell":
                pending_sell[p.order["mint"]] = pending_sell.get(p.order["mint"], 0) + int(p.order["token_amount"])
            else:
                pending_buy_mints.add(p.order["mint"])

        def add_sell(mint, tokens, slip):
            if tokens <= 0 or len(orders) >= max_orders:
                return False
            orders.append({"side": "sell", "mint": mint, "token_amount": tokens, "max_slippage_bps": slip})
            pending_sell[mint] = pending_sell.get(mint, 0) + tokens
            return True

        exit_all = elapsed >= P["exit_all_at"]
        mode = P["mode"]

        # ---- exits & adds on held positions
        for mint in sorted(state.positions):
            holding = state.positions[mint]
            tokens = holding.token_amount
            avail = tokens - pending_sell.get(mint, 0)
            info = pos_info.get(mint)
            tape = tapes.get(mint)
            if info is None:
                info = {"entry_slot": slot, "entry_px": tape.trades[-1][4] if tape and tape.trades else 0,
                        "entry_high": 0, "committed": holding.cost_lamports, "peak_val": 0,
                        "tp_stage": 0, "kind": "probe" if mint in probe_state else mode,
                        "weak": False, "last_add_slot": slot}
                pos_info[mint] = info
            cv = close_value(mint, tokens, tx_fee)
            if cv > info["peak_val"]:
                info["peak_val"] = cv
            cost = holding.cost_lamports
            net = (cv * BPS) // cost - BPS if cost > 0 else 0
            held_slots = slot - info["entry_slot"]
            stale_slots = slot - tape.last_slot if tape else 0
            kind = info["kind"]
            full = False
            slip = BPS
            if exit_all or kind == "probe":
                full = True
            elif mint in creator_sold_now and kind in ("snipe", "mom"):
                full = True
            elif mint in dump_now and net < 1000:
                full = True
            if not full:
                if kind == "rev":
                    mh = P["rev_weak_max_hold"] if info["weak"] else P["rev_max_hold"]
                    peak_net = (info["peak_val"] * BPS) // cost - BPS if cost > 0 else 0
                    if net >= P["rev_tp"] or net <= P["rev_sl"] or held_slots >= mh or stale_slots >= P["stale"]:
                        full = True
                        slip = P["rev_sell_slip"] if net >= P["rev_tp"] else BPS
                    elif peak_net >= P["rev_trail_arm"] and peak_net - net >= P["rev_trail_give"]:
                        full = True
                        slip = P["rev_sell_slip"]
                    elif info["entry_high"] > info["entry_px"] > 0 and tape is not None and tape.trades:
                        px_now = tape.trades[-1][4]
                        gap = info["entry_high"] - info["entry_px"]
                        if px_now >= info["entry_px"] + gap * P["rev_recover_bps"] // BPS:
                            full = True
                            slip = P["rev_sell_slip"]
                elif kind == "mom":
                    peak_net = (info["peak_val"] * BPS) // cost - BPS if cost > 0 else 0
                    if net <= P["mom_sl"]:
                        full = True
                    elif peak_net >= P["mom_trail_arm"] and cv * BPS <= info["peak_val"] * (BPS - P["mom_trail_give"]):
                        full = True
                    elif held_slots >= P["mom_max_hold"]:
                        full = True
                    elif held_slots >= P["mom_time_stop"] and net < 0:
                        full = True
                    elif stale_slots >= P["stale"]:
                        full = True
                elif kind == "snipe":
                    peak_net = (info["peak_val"] * BPS) // cost - BPS if cost > 0 else 0
                    if net <= P["snipe_sl"] or held_slots >= P["snipe_max_hold"] or stale_slots >= 200:
                        full = True
                    elif info["tp_stage"] == 0 and net >= P["snipe_tp1"]:
                        amt = tokens // 2
                        if amt > 0 and amt <= avail and add_sell(mint, amt, 2500):
                            info["tp_stage"] = 1
                    elif net >= P["snipe_tp"]:
                        full = True
                    elif peak_net >= P["snipe_trail_arm"] and peak_net - net >= P["snipe_trail_give"]:
                        full = True
            if full:
                if avail > 0:
                    add_sell(mint, avail, slip)
                continue
            # adds (rev tranches / mom pyramid)
            if avail > 0 and mint not in pending_buy_mints and elapsed < P["no_buy_after"]:
                eff = eff_reserves(mint)
                if eff is not None and tape is not None and not tape.complete:
                    cap = eff[2] * state.hello["caps"]["max_order_bps_of_real_reserve"] // BPS
                    px_now = tape.trades[-1][4] if tape.trades else 0
                    size = 0
                    if kind == "rev":
                        maxpos = info.get("max_pos", P["rev_weak_max_pos"] if info["weak"] else P["rev_max_pos"])
                        tranche = P["rev_weak_tranche"] if info["weak"] else P["rev_tranche"]
                        if info["committed"] < maxpos and slot - info["last_add_slot"] >= 20 and net >= P["rev_add_min_net"]:
                            if info["entry_px"] > 0 and info["entry_px"] * (BPS - P["rev_add_band"]) <= px_now * BPS <= info["entry_px"] * (BPS + P["rev_add_band"]):
                                size = min(cap, tranche, maxpos - info["committed"])
                    elif kind == "mom":
                        if info["committed"] < P["mom_stake"] and slot - info["last_add_slot"] >= 10 and net >= 800:
                            if px_now >= info["entry_px"] * 98 // 100:
                                st = window_stats(tape, slot, P["mom_window"])
                                if st is not None and st["net"] > 0:
                                    size = min(cap, P["mom_add"], P["mom_stake"] - info["committed"])
                                    info["entry_px"] = px_now
                    if size >= 8_000_000 and len(orders) < max_orders:
                        slip_b = P["rev_buy_slip"] if kind == "rev" else P["mom_buy_slip"]
                        orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                                       "max_slippage_bps": slip_b})
                        info["committed"] += size
                        info["last_add_slot"] = slot

        # ---- entries
        equity = state.cash
        for mint, holding in state.positions.items():
            cv = close_value(mint, holding.token_amount, tx_fee)
            if cv > 0:
                equity += cv
        pnl_est = equity - start_cash[0]
        main_off = pnl_est <= P["brake_off"] or slot < pause_until[0]
        scale_num, scale_den = (1, 2) if pnl_est <= P["brake_half"] else (1, 1)
        if len(recent_rt) >= 4 and sum(recent_rt) <= P["adapt_half"]:
            scale_num, scale_den = 1, 2

        open_potential = sum(1 for m in state.positions if bought.get(m, 0) >= 10_000_000)
        for p in state.pending.values():
            if p.order["side"] == "buy" and int(p.order["quote_lamports"]) >= 10_000_000:
                open_potential += 1
        have = len(credited) + open_potential
        pace_target = 20 * elapsed * 115 // (window * 100) if window > 0 else 20
        probe_on = have < pace_target or (elapsed > window - 3600 and have < 20)

        free = state.free_cash_lamports()
        for o in orders:
            free -= tx_fee
            if o["side"] == "buy":
                free -= o["quote_lamports"]
        slots_free = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        weak_open = sum(1 for i in pos_info.values() if i.get("weak"))

        cands = []
        seen = set()
        for mint in traded_now:
            if mint in seen or mint in state.positions or mint in pending_buy_mints:
                continue
            seen.add(mint)
            tape = tapes.get(mint)
            if tape is None or tape.complete:
                continue
            if entries.get(mint, 0) >= P["max_entries"]:
                continue
            if slot < cool_until.get(mint, -1):
                continue
            eff = eff_reserves(mint)
            if eff is None:
                continue
            rq = eff[2]
            cap = rq * state.hello["caps"]["max_order_bps_of_real_reserve"] // BPS
            age = slot - tape.created_slot
            if not main_off and elapsed < P["no_buy_after"]:
                got = entry_signal(P, tape, slot, rq, age)
                if got is not None:
                    score, size, weak, kind = got
                    size = min(cap, size * scale_num // scale_den)
                    if size >= 8_000_000:
                        cands.append((-score, mint, size, weak, False, kind))
                        continue
            if probe_on and elapsed < P["probe_until"] and mint not in credited and entries.get(mint, 0) == 0:
                if rq >= 1_200_000_000 and age >= 30 and slot - tape.last_slot <= 40 and tape.creator_sold_slot <= slot - 200:
                    size = min(cap, P["probe_size"])
                    if size >= 11_000_000:
                        cands.append((0, mint, size, False, True, "probe"))
        cands.sort()
        for _neg, mint, size, weak, is_probe, kind in cands:
            if slots_free <= 0 or len(orders) >= max_orders:
                break
            if free < size + tx_fee:
                continue
            if weak and weak_open >= P["rev_max_weak_open"]:
                continue
            slip_b = {"rev": P["rev_buy_slip"], "mom": P["mom_buy_slip"], "snipe": P["snipe_buy_slip"], "probe": 1500}[kind]
            orders.append({"side": "buy", "mint": mint, "quote_lamports": size, "max_slippage_bps": slip_b})
            entries[mint] = entries.get(mint, 0) + 1
            tape = tapes[mint]
            px_now = tape.trades[-1][4] if tape.trades else 0
            eff0 = eff_reserves(mint)
            rq0 = eff0[2] if eff0 else 0
            max_pos = P["rev_weak_max_pos"] if weak else min(P["rev_max_pos"], max(size, rq0 * P["rev_pos_rq_bps"] // BPS))
            pos_info[mint] = {"entry_slot": slot, "entry_px": px_now,
                              "entry_high": high_over(tape, slot, P["rev_high_window"]),
                              "committed": size, "peak_val": 0, "tp_stage": 0,
                              "kind": kind, "weak": weak, "max_pos": max_pos,
                              "last_add_slot": slot}
            if is_probe:
                probe_state[mint] = "buying"
            if weak:
                weak_open += 1
            free -= size + tx_fee
            slots_free -= 1
        return orders

    return on_batch


def entry_signal(P, tape, slot, rq, age):
    """Returns (score, size, weak, kind) or None."""
    mode = P["mode"]
    if mode == "hybrid":
        if age <= P["snipe_max_age"]:
            got = _snipe_signal(P, tape, slot, rq, age)
            return got + ("snipe",) if got else None
        got = _rev_signal(P, tape, slot, rq, age)
        return got + ("rev",) if got else None
    if mode == "snipe":
        got = _snipe_signal(P, tape, slot, rq, age)
        return got + ("snipe",) if got else None
    if mode == "mom":
        got = _mom_signal(P, tape, slot, rq, age)
        return got + ("mom",) if got else None
    got = _rev_signal(P, tape, slot, rq, age)
    return got + ("rev",) if got else None


def _snipe_signal(P, tape, slot, rq, age):
        if age > P["snipe_max_age"] or rq < P["snipe_rq_min"] or rq > P["snipe_rq_max"]:
            return None
        if tape.creator_sold_slot >= 0:
            return None
        if tape.dev_buy_create_slot > P["snipe_dev_max"]:
            return None
        non_creator_buyers = {u for u in tape.buyers_all if u != tape.creator}
        if len(non_creator_buyers) > P["snipe_max_buyers"]:
            return None
        px = tape.trades[-1][4]
        runup = px * BPS // tape.launch_px - BPS if tape.launch_px else 0
        if runup > P["snipe_max_runup"]:
            return None
        sold_q = sum(q for (_s, b, q, _u, _p) in tape.trades if not b)
        bought_q = sum(q for (_s, b, q, _u, _p) in tape.trades if b)
        if bought_q > 0 and sold_q * BPS // bought_q > 3000:
            return None
        return (runup, P["snipe_stake"], False)


def _mom_signal(P, tape, slot, rq, age):
        if age < P["mom_min_age"] or rq < P["mom_rq_min"] or rq > P["mom_rq_max"]:
            return None
        if tape.creator_sold_slot >= 0:
            return None
        st = window_stats(tape, slot, P["mom_window"])
        if st is None:
            return None
        if st["net"] < P["mom_min_net"] or st["nb"] < P["mom_min_buys"] or st["buyers"] < P["mom_min_buyers"]:
            return None
        if st["chg"] < P["mom_up_min"] or st["chg"] > P["mom_up_max"]:
            return None
        if st["net_new"] < st["net_old"] or st["net_new"] <= 0:
            return None
        if st["hi_px"] > 0 and st["last_px"] * BPS < st["hi_px"] * P["mom_near_high"]:
            return None
        return (st["net"] // 1_000_000 + st["chg"], P["mom_initial"], False)


def _rev_signal(P, tape, slot, rq, age):
    if age < P["rev_min_age"]:
        return None
    hi, hi_rq, hi_slot = high_rq_over(tape, slot, P["rev_high_window"])
    if hi <= 0:
        return None
    if slot - hi_slot < P["rev_since_hi_min"]:
        return None
    px = tape.trades[-1][4]
    dd = BPS - px * BPS // hi
    p30 = px_ago(tape, slot, 30)
    if p30 > 0 and px * BPS // p30 - BPS < P["rev_stab_bps"]:
        return None
    if P["rev_buyers90_min"] > 0:
        st90 = window_stats(tape, slot, 90)
        if st90 is None or st90["buyers"] < P["rev_buyers90_min"]:
            return None
    strong = rq >= P["rev_strong_rq"]
    if strong:
        if dd < P["rev_dd_min"] or dd > P["rev_dd_max"] or hi_rq < P["rev_hi_rq_min"]:
            return None
        size, weak = P["rev_tranche"], False
    else:
        if rq < P["rev_weak_rq_min"] or dd < P["rev_weak_dd_min"] or dd > P["rev_weak_dd_max"]:
            return None
        size, weak = P["rev_weak_tranche"], True
    last6 = list(tape.trades)[-6:]
    if len(last6) < 4:
        return None
    nb = sum(1 for x in last6 if x[1])
    if nb < 3 or not last6[-1][1]:
        return None
    net6 = sum(x[2] if x[1] else -x[2] for x in last6)
    if net6 < 0:
        return None
    if tape.creator_sold_slot > slot - 100:
        return None
    return (dd, size, weak)


on_batch = make_on_batch()

if __name__ == "__main__":
    makefun_bot.run(on_batch)
