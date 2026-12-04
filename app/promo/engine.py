"""Best-price engine. Pure: (rule set, cart, customer context) -> priced result + trace. No I/O.

How a cart is priced
--------------------
1. Index lookup: only rules whose skus/categories appear in the cart (plus order-level rules).
2. Eligibility: conditions (nth visit), customer limits (supplied by the caller), thresholds.
3. Item-level promotions become *options*: one application of one rule = a set of unit slots
   plus the saving it gives. Units in one cart line are interchangeable, so an option uses
   "k units of line i" rather than named units. This keeps the search space small.
4. Choosing options is an integer packing problem (each unit used by at most one item
   promotion, at most one rule per exclusivity group, max_applications per rule).
   It is solved exactly with depth-first branch-and-bound:
     * incumbent from a greedy pass (so the answer is never worse than greedy),
     * upper bound = current saving + for every remaining unit the best saving-per-unit
       of any option that could still use it,
     * a deterministic node budget (not a wall-clock timer, so replicas and replays agree).
   Pass 1 (options ordered by saving per unit) finds the best saving V*.
   Pass 2 (options in preference order: priority desc, rule id asc) finds the
   lexicographically first combination worth exactly V*. That is the tie-break.
5. Order-level threshold rules: at most one applies (deliberate scope choice). For each
   candidate the item search is re-run with a cap so the post-item subtotal stays above the
   threshold, because a bigger item discount can push the cart below it.
6. Discounts are attributed to units, order-level discount is spread over lines and units
   with the largest-remainder method, so every line and unit amount adds up exactly.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from itertools import combinations_with_replacement, product

from .money import percent_of, spread
from .rules import PER_UNIT_KINDS, Rule, RuleSet

DEFAULT_NODE_BUDGET = 20_000   # shared by every search in one price() call
PATTERN_CAP = 48               # max distinct unit-patterns kept per combo rule
ENUM_CAP = 3_000               # max groups examined per combo rule
MAX_SEARCH_OPTIONS = 600       # deeper than this, keep the greedy answer (recursion depth = options)


@dataclass(frozen=True)
class Line:
    line_id: str
    sku: str
    category: str
    unit_price: int
    qty: int


@dataclass
class Context:
    customer_id: str | None = None
    visit_number: int | None = None                  # visit number this order would be, in the month
    unavailable: dict = field(default_factory=dict)  # rule_id -> reason (e.g. customer limit used)


@dataclass(frozen=True)
class Option:
    rule: Rule
    usage: tuple      # ((line_idx, units), ...) sorted by line
    saving: int
    size: int         # units consumed
    slots: tuple      # ((line_idx, discount_on_that_unit), ...) one per unit


class _Budget:
    def __init__(self, nodes: int):
        self.left = nodes
        self.used = 0
        self.exhausted = False


class _OutOfNodes(Exception):
    pass


# ------------------------------------------------------------------ eligibility


def _ineligible_reason(r: Rule, ctx: Context, subtotal: int) -> str | None:
    if r.id in ctx.unavailable:
        return ctx.unavailable[r.id]
    if (r.nth_visit or r.limit_days) and not ctx.customer_id:
        return "requires_customer"
    if r.nth_visit and ctx.visit_number != r.nth_visit:
        return f"condition_not_met:nth_visit_in_month={r.nth_visit},this_visit={ctx.visit_number}"
    if r.kind == "order_threshold" and r.min_subtotal > subtotal:
        return f"threshold_not_met:min_subtotal={r.min_subtotal},subtotal={subtotal}"
    return None


# ------------------------------------------------------------------ option generation


def _per_unit_saving(r: Rule, price: int) -> int:
    return percent_of(price, r.percent_bp) if r.kind == "percent_off" else min(r.amount, price)


def _group_option(r: Rule, group: list[int], lines: list[Line], free: list[int] | None) -> Option | None:
    """Build an option from a list of line indices (one entry per unit)."""
    usage = Counter(group)
    if any(usage[i] > lines[i].qty for i in usage):
        return None
    group = sorted(group)
    prices = [lines[i].unit_price for i in group]
    if free is not None:                       # buy_x_get_y: listed units are free
        remaining = Counter(free)
        discounts = []
        for i in group:
            if remaining[i]:
                remaining[i] -= 1
                discounts.append(lines[i].unit_price)
            else:
                discounts.append(0)
        saving = sum(discounts)
    else:                                      # bundle: spread the saving by unit price
        saving = sum(prices) - r.bundle_price
        if saving <= 0:
            return None
        discounts = spread(saving, prices)
    if saving <= 0:
        return None
    return Option(r, tuple(sorted(usage.items())), saving, len(group), tuple(zip(group, discounts)))


def _bxgy_options(r: Rule, lines: list[Line]) -> tuple[list[Option], bool]:
    (bt, bx), (gt, gy) = r.buy, r.get
    buy = [i for i, ln in enumerate(lines) if bt.matches(ln.sku, ln.category)]
    get = [i for i, ln in enumerate(lines) if gt.matches(ln.sku, ln.category)]
    get_set, buy_set = set(get), set(buy)
    seen: dict = {}
    evaluated, truncated = 0, False
    for b in combinations_with_replacement(buy, bx):
        for g in combinations_with_replacement(get, gy):
            evaluated += 1
            if evaluated > ENUM_CAP:
                truncated = True
                break
            group = list(b + g)
            key = tuple(sorted(Counter(group).items()))
            if key in seen:
                continue
            # "cheapest free": the gy cheapest get-eligible units in the group are free,
            # and everything left must be buy-eligible.
            cands = sorted((lines[i].unit_price, i) for i in group if i in get_set)
            free = [i for _, i in cands[:gy]]
            rest = Counter(group) - Counter(free)
            if all(i in buy_set for i in rest.elements()):
                seen[key] = _group_option(r, group, lines, free)
            else:
                seen[key] = None
        if truncated:
            break
    return _keep_best([o for o in seen.values() if o]), truncated


def _bundle_options(r: Rule, lines: list[Line]) -> tuple[list[Option], bool]:
    per_comp = []
    for t, q in r.components:
        elig = [i for i, ln in enumerate(lines) if t.matches(ln.sku, ln.category)]
        if not elig:
            return [], False
        per_comp.append(list(combinations_with_replacement(elig, q)))
    seen: dict = {}
    truncated = False
    for evaluated, parts in enumerate(product(*per_comp)):
        if evaluated >= ENUM_CAP:
            truncated = True
            break
        group = [i for p in parts for i in p]
        key = tuple(sorted(Counter(group).items()))
        if key not in seen:
            seen[key] = _group_option(r, group, lines, None)
    return _keep_best([o for o in seen.values() if o]), truncated


def _keep_best(opts: list[Option]) -> list[Option]:
    opts.sort(key=lambda o: (-o.saving, o.usage))
    return opts[:PATTERN_CAP]


def _build_options(rules: list[Rule], lines: list[Line]) -> tuple[list[Option], bool, set]:
    opts: list[Option] = []
    truncated = False
    no_option_rules = set()
    for r in rules:
        if r.kind in PER_UNIT_KINDS:
            got = [Option(r, ((i, 1),), s, 1, ((i, s),))
                   for i, ln in enumerate(lines)
                   if r.target.matches(ln.sku, ln.category) and (s := _per_unit_saving(r, ln.unit_price)) > 0]
        else:
            got, t = (_bxgy_options if r.kind == "buy_x_get_y" else _bundle_options)(r, lines)
            truncated |= t
        if not got:
            no_option_rules.add(r.id)
        opts.extend(got)
    return opts, truncated, no_option_rules


def _prune_dominated(opts: list[Option], strict: bool) -> list[Option]:
    """Drop per-unit options that can never be in the chosen answer.

    An option is dominated on a line if an ungrouped, unlimited per-unit rule gives the same
    line a bigger saving (or the same saving and is preferred). Swapping to the dominator is
    always feasible, so the dominated option can only lose. With a spend cap a smaller saving
    can be useful (stay above a threshold), so only equal-saving dominance is used then.
    """
    best: dict[int, Option] = {}
    for o in opts:
        r = o.rule
        if r.kind in PER_UNIT_KINDS and r.group is None and r.max_apps is None:
            li = o.usage[0][0]
            cur = best.get(li)
            if cur is None or (-o.saving, r.pref_key) < (-cur.saving, cur.rule.pref_key):
                best[li] = o
    out = []
    for o in opts:
        d = best.get(o.usage[0][0]) if o.rule.kind in PER_UNIT_KINDS else None
        if d is not None and d is not o:
            if (strict and d.saving > o.saving) or (d.saving == o.saving and d.rule.pref_key < o.rule.pref_key):
                continue
        out.append(o)
    return out


# ------------------------------------------------------------------ branch and bound


def _components(opts: list[Option]) -> list[list[int]]:
    """Split options into independent groups: two options interact only if they share a cart
    line, an exclusivity group or a rule (max_applications). Each group is searched on its own,
    which turns one exponential search into several small ones. The best answer and the
    tie-break both decompose, because the groups share no constraint."""
    parent = list(range(len(opts)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    first_seen: dict = {}
    for k, o in enumerate(opts):
        keys = [("line", li) for li, _ in o.usage] + [("rule", o.rule.id)]
        if o.rule.group is not None:
            keys.append(("group", o.rule.group))
        for key in keys:
            if key in first_seen:
                parent[find(k)] = find(first_seen[key])
            else:
                first_seen[key] = k
    comps: dict = {}
    for k in range(len(opts)):
        comps.setdefault(find(k), []).append(k)
    return [comps[root] for root in sorted(comps)]


@dataclass
class _Solution:
    value: int
    counts: dict           # option index -> applications
    complete: bool


class _State:
    """Mutable search state: units left per line, applications per rule, group owners."""

    def __init__(self, opts: list[Option], usage: list[tuple], qty: list[int], cap: int | None):
        self.opts, self.usage, self.cap = opts, usage, cap
        self.left = qty[:]
        self.uses = Counter()
        self.owner: dict = {}
        self.refs = Counter()
        self.vec = [0] * len(opts)

    def max_apps(self, k: int, value: int) -> int:
        o = self.opts[k]
        r = o.rule
        if r.group is not None and self.owner.get(r.group, r.id) != r.id:
            return 0
        m = min(self.left[li] // u for li, u in self.usage[k])
        if r.max_apps is not None:
            m = min(m, r.max_apps - self.uses[r.id])
        if self.cap is not None:
            m = min(m, (self.cap - value) // o.saving)
        return max(m, 0)

    def apply(self, k: int, times: int) -> None:
        """times may be negative to undo."""
        o = self.opts[k]
        for li, u in self.usage[k]:
            self.left[li] -= u * times
        self.uses[o.rule.id] += times
        self.vec[k] += times
        g = o.rule.group
        if g is not None:
            if times > 0:
                self.owner[g] = o.rule.id
            self.refs[g] += times
            if self.refs[g] == 0:
                self.owner.pop(g, None)

    def snapshot(self) -> dict:
        return {k: c for k, c in enumerate(self.vec) if c}


def _search(opts: list[Option], lines: list[Line], cap: int | None, budget: _Budget) -> _Solution:
    n = len(opts)
    # work on the component's own lines only, so bounds cost O(lines touched), not O(cart)
    local = sorted({li for o in opts for li, _ in o.usage})
    pos_of = {li: j for j, li in enumerate(local)}
    qty = [lines[li].qty for li in local]
    usage = [tuple((pos_of[li], u) for li, u in o.usage) for o in opts]
    by_ratio = sorted(range(n), key=lambda k: (-opts[k].saving / opts[k].size, opts[k].rule.pref_key, -opts[k].saving, opts[k].usage))
    by_pref = sorted(range(n), key=lambda k: (opts[k].rule.pref_key, -opts[k].saving, opts[k].usage))

    def suffix_bounds(order):
        """Two valid upper bounds on what options order[pos:] can still add; we use the smaller.
        A: every remaining unit earns at most the best saving-per-unit of any option that could
           still use it (each unit sits in at most one option).
        B: same, but rules with max_applications are counted as (applications left) x (their
           best saving) instead, which is much tighter for "once per order" combos."""
        n_pos = len(order) + 1
        all_rules = [[0] * len(local) for _ in range(n_pos)]
        unlimited = [[0] * len(local) for _ in range(n_pos)]
        limited = [()] * n_pos
        best_saving: dict = {}
        for pos in range(len(order) - 1, -1, -1):
            o = opts[order[pos]]
            per_unit = -(-o.saving // o.size)          # ceil
            rows = [all_rules[pos + 1][:]]
            if o.rule.max_apps is None:
                rows.append(unlimited[pos + 1][:])
            else:
                unlimited[pos] = unlimited[pos + 1]
                if o.saving > best_saving.get(o.rule.id, (0, 0))[1]:
                    best_saving[o.rule.id] = (o.rule.max_apps, o.saving)
            for row in rows:
                for li, _ in usage[order[pos]]:
                    if per_unit > row[li]:
                        row[li] = per_unit
            all_rules[pos] = rows[0]
            if len(rows) == 2:
                unlimited[pos] = rows[1]
            limited[pos] = tuple((rid, m, sv) for rid, (m, sv) in best_saving.items())
        return all_rules, unlimited, limited

    def bound(st, pos, sbs):
        all_rules, unlimited, limited = sbs
        a = sum(x * y for x, y in zip(st.left, all_rules[pos]))
        b = sum(x * y for x, y in zip(st.left, unlimited[pos]))
        for rid, m, sv in limited[pos]:
            b += (m - st.uses[rid]) * sv
            if b >= a:
                return a
        return b

    def tick():
        budget.used += 1
        budget.left -= 1
        if budget.left < 0:
            budget.exhausted = True
            raise _OutOfNodes

    # greedy incumbent
    st = _State(opts, usage, qty, cap)
    value = 0
    for k in by_ratio:
        m = st.max_apps(k, value)
        if m:
            st.apply(k, m)
            value += m * opts[k].saving
    best = _Solution(value, st.snapshot(), True)
    if n > MAX_SEARCH_OPTIONS:
        budget.exhausted = True
        return _Solution(best.value, best.counts, False)

    # pass 1: best value, options in saving-per-unit order
    sb1 = suffix_bounds(by_ratio)
    st = _State(opts, usage, qty, cap)

    def dfs1(pos, value):
        tick()
        if value > best.value:
            best.value, best.counts = value, st.snapshot()
        if pos == n:
            return
        ub = value + bound(st, pos, sb1)
        if cap is not None and ub > cap:
            ub = cap
        if ub <= best.value:
            return
        k = by_ratio[pos]
        for t in range(st.max_apps(k, value), -1, -1):
            st.apply(k, t)
            try:
                dfs1(pos + 1, value + t * opts[k].saving)
            finally:
                st.apply(k, -t)

    try:
        dfs1(0, 0)
    except _OutOfNodes:
        best.complete = False
    if best.value == 0:
        return _Solution(0, {}, best.complete)

    # pass 2: canonical tie-break, first combination worth exactly best.value in preference order
    target = best.value
    sb2 = suffix_bounds(by_pref)
    st = _State(opts, usage, qty, cap)
    found: list = []

    def dfs2(pos, value):
        tick()
        if value == target:
            found.append(st.snapshot())
            return True
        if pos == n:
            return False
        if value + bound(st, pos, sb2) < target:
            return False
        k = by_pref[pos]
        for t in range(st.max_apps(k, value), -1, -1):
            if value + t * opts[k].saving > target:
                continue
            st.apply(k, t)
            try:
                if dfs2(pos + 1, value + t * opts[k].saving):
                    return True
            finally:
                st.apply(k, -t)
        return False

    try:
        dfs2(0, 0)
    except _OutOfNodes:
        return _Solution(best.value, best.counts, False)
    return _Solution(target, found[0] if found else best.counts, best.complete)


# ------------------------------------------------------------------ pricing


def _order_saving(r: Rule, post_item_subtotal: int) -> int:
    if r.percent_bp is not None:
        return percent_of(post_item_subtotal, r.percent_bp)
    return min(r.amount, post_item_subtotal)


def price(ruleset: RuleSet, lines: list[Line], ctx: Context, node_budget: int = DEFAULT_NODE_BUDGET) -> dict:
    subtotal = sum(ln.unit_price * ln.qty for ln in lines)
    relevant = ruleset.relevant(lines)
    rejected: dict[str, str] = {}
    eligible = []
    for r in relevant:
        reason = _ineligible_reason(r, ctx, subtotal)
        if reason:
            rejected[r.id] = reason
        else:
            eligible.append(r)
    item_rules = [r for r in eligible if r.kind != "order_threshold"]
    order_rules = [r for r in eligible if r.kind == "order_threshold"]

    all_opts, truncated, no_option = _build_options(item_rules, lines)
    budget = _Budget(node_budget)

    def run(cap, locked_group):
        allowed = [o for o in all_opts if locked_group is None or o.rule.group != locked_group]
        opts = _prune_dominated(allowed, strict=True)
        total = _Solution(0, {}, True)
        for comp in _components(opts):           # independent sub-problems, solved separately
            if len(comp) == 1:                   # most components: one option, nothing to search
                o = opts[comp[0]]
                times = min(lines[li].qty // u for li, u in o.usage)
                if o.rule.max_apps is not None:
                    times = min(times, o.rule.max_apps)
                if times:
                    total.value += times * o.saving
                    total.counts[comp[0]] = times
                continue
            sub = _search([opts[k] for k in comp], lines, None, budget)
            total.value += sub.value
            total.complete &= sub.complete
            total.counts.update({comp[k]: c for k, c in sub.counts.items()})
        if cap is None or total.value <= cap:    # cap does not bind: the free optimum is feasible
            return opts, total
        opts = _prune_dominated(allowed, strict=False)
        return opts, _search(opts, lines, cap, budget)   # a binding cap couples everything

    base_opts, base = run(None, None)
    base_groups = {base_opts[k].rule.group for k in base.counts}
    # candidate = (total, tie_key, order_rule, opts, solution)
    best = (subtotal - base.value, (1,), None, base_opts, base)
    for r in order_rules:
        cap = subtotal - r.min_subtotal
        key = (0,) + r.pref_key
        optimistic = subtotal - min(base.value, cap)
        if (optimistic - _order_saving(r, optimistic), key) >= best[:2]:
            continue
        if base.value <= cap and (r.group is None or r.group not in base_groups):
            opts, sol = base_opts, base
        else:
            opts, sol = run(cap, r.group)
        x = subtotal - sol.value
        cand = (x - _order_saving(r, x), key, r, opts, sol)
        if cand[:2] < best[:2]:
            best = cand
    _, _, order_rule, opts, sol = best
    return _assemble(ruleset.version, lines, subtotal, relevant, rejected, no_option,
                     opts, sol, order_rule, budget, truncated)


def _assemble(version, lines, subtotal, relevant, rejected, no_option, opts, sol, order_rule, budget, truncated):
    unit_disc = [[0] * ln.qty for ln in lines]
    unit_rules = [[[] for _ in range(ln.qty)] for ln in lines]
    next_unit = [0] * len(lines)
    applied: dict[str, dict] = {}
    group_owner: dict[str, str] = {}
    chosen = sorted(sol.counts, key=lambda k: (opts[k].rule.pref_key, -opts[k].saving, opts[k].usage))
    for k in chosen:
        o = opts[k]
        entry = applied.setdefault(o.rule.id, {"rule": o.rule.id, "units": [], "saving": 0, "applications": 0})
        if o.rule.group:
            group_owner[o.rule.group] = o.rule.id
        for _ in range(sol.counts[k]):
            entry["applications"] += 1
            entry["saving"] += o.saving
            for li, d in o.slots:
                u = next_unit[li]
                next_unit[li] += 1
                unit_disc[li][u] += d
                unit_rules[li][u].append(o.rule.id)
                entry["units"].append(f"{lines[li].line_id}#{u + 1}")
    item_discount = sum(map(sum, unit_disc))
    order_discount = 0
    applied_list = list(applied.values())
    if order_rule is not None:
        order_discount = _order_saving(order_rule, subtotal - item_discount)
        line_nets = [ln.unit_price * ln.qty - sum(unit_disc[i]) for i, ln in enumerate(lines)]
        per_line = spread(order_discount, line_nets)
        for i, ln in enumerate(lines):
            unit_nets = [ln.unit_price - d for d in unit_disc[i]]
            for u, extra in enumerate(spread(per_line[i], unit_nets)):
                unit_disc[i][u] += extra
                if extra:
                    unit_rules[i][u].append(order_rule.id)
        if order_rule.group:
            group_owner[order_rule.group] = order_rule.id
        applied_list.append({"rule": order_rule.id, "scope": "order", "saving": order_discount,
                             "lines": [{"line_id": lines[i].line_id, "amount": a} for i, a in enumerate(per_line) if a]})

    applied_ids = {a["rule"] for a in applied_list}
    for r in relevant:
        if r.id in applied_ids or r.id in rejected:
            continue
        owner = group_owner.get(r.group) if r.group else None
        if owner and owner != r.id:
            rejected[r.id] = f"exclusive_with:{owner}"
        elif r.kind == "order_threshold" and order_rule is not None:
            rejected[r.id] = f"exclusive_with:{order_rule.id}"   # one order-level promotion per cart
        elif r.id in no_option:
            rejected[r.id] = "insufficient_items"
        else:
            rejected[r.id] = "worse_total"

    out_lines = []
    for i, ln in enumerate(lines):
        units = [{"unit": f"{ln.line_id}#{u + 1}", "discount": d, "net": ln.unit_price - d, "rules": unit_rules[i][u]}
                 for u, d in enumerate(unit_disc[i])]
        disc = sum(unit_disc[i])
        out_lines.append({"line_id": ln.line_id, "sku": ln.sku, "qty": ln.qty, "unit_price": ln.unit_price,
                          "gross": ln.unit_price * ln.qty, "discount": disc,
                          "net": ln.unit_price * ln.qty - disc, "units": units})
    total_discount = item_discount + order_discount
    pref = {r.id: r.pref_key for r in relevant}
    return {
        "version": version,
        "subtotal": subtotal,
        "item_discount": item_discount,
        "order_discount": order_discount,
        "total_discount": total_discount,
        "total": subtotal - total_discount,
        "lines": out_lines,
        "trace": {
            "version": version,
            "applied": applied_list,
            "rejected": [{"rule": rid, "reason": rejected[rid]} for rid in sorted(rejected, key=lambda x: pref[x])],
            "search": {"nodes": budget.used, "complete": sol.complete and not budget.exhausted,
                       "patterns_truncated": truncated},
        },
    }
