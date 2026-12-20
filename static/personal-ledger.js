(() => {
  const node = id => document.getElementById(id);
  const escape = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[c]));
  let owner, data = {}, onChange, sequence = 0;
  const euro = new Intl.NumberFormat((window.I18N && window.I18N.locale) || undefined, {style:"currency", currency:"EUR", useGrouping:"always"});
  const amount = value => euro.format(value);
  const options = selected => (data.categories || []).map(category => `<option value="${escape(category)}" ${category === selected ? "selected" : ""}>${escape(category)}</option>`).join("");
  // Subcategories in use per category, offered as suggestions (one datalist per category).
  const subcategoryList = category => {
    const index = Object.keys(data.subcategories || {}).indexOf(category);
    return index < 0 ? "" : `ledger-subcategories-${index}`;
  };
  const rowKey = row => row.movement_id !== null && row.movement_id !== undefined ? `m${row.movement_id}` : row.cash_id ? `c${row.cash_id}` : "";
  // A row as money in (+) or out (−).
  const signed = row => row.cash_id ? Number(row.native_amount || 0)
    : ["income", "credit", "refund", "top_up"].includes(row.flow_kind) ? Number(row.amount_eur || 0) : -Number(row.amount_eur || 0);
  function dialog(title, content) {
    node("personal-ledger-title").textContent = title;
    node("personal-ledger-editor").innerHTML = content;
    node("personal-ledger-error").textContent = "";
    node("personal-ledger-dialog").showModal();
  }
  function renderCash() {
    const cash = data.cash_ledger || {};
    node("cash-ledger-balance").textContent = cash.balance == null ? "Set an opening balance to track cash" : `Cash balance: ${amount(cash.balance)} · Opening: ${amount(cash.opening_balance)}`;
    node("cash-ledger-rows").innerHTML = (data.cash_rows || []).slice().reverse().map(row => `<tr>
      <td>${escape(row.date)}</td><td>${escape(row.merchant)}</td><td>${escape(row.category)}</td>
      <td>${amount(row.native_amount)}</td><td><button type="button" data-cash-edit="${escape(row.cash_id)}">Edit</button> <button type="button" data-cash-delete="${escape(row.cash_id)}">Delete</button></td></tr>`).join("") || '<tr><td colspan="5">No manual cash entries yet</td></tr>';
  }
  function renderAll() {
    renderCash(); renderDatalists(); renderHealth(); renderQueue(); renderGroups(); renderMonth(); renderRecurring();
  }
  function renderDatalists() {
    const holder = node("ledger-datalists");
    if (!holder) return;
    holder.innerHTML = Object.values(data.subcategories || {}).map((names, index) =>
      `<datalist id="ledger-subcategories-${index}">${names.map(name => `<option value="${escape(name)}"></option>`).join("")}</datalist>`).join("");
  }
  // Data check: stale imports, accounts no balance anchors, a negative cash ledger, uncategorised spending.
  function renderHealth() {
    const holder = node("ledger-health"), list = node("ledger-health-list");
    if (!holder || !list) return;
    const today = new Date();
    const age = day => Math.floor((today - new Date(`${day}T00:00:00`)) / 86400000);
    const items = [];
    for (const source of data.coverage || []) {
      const days = age(source.last_date);
      if (source.source === "Cash") {
        if (days > 90) items.push(["", `Cash ledger: no entries since ${source.last_date}.`]);
      } else if (days > 40) {
        items.push(["warning", `${source.source}: latest transaction ${source.last_date}, ${days} days ago. Import a newer statement.`]);
      }
    }
    const unanchored = (data.reconciliation?.accounts || []).filter(account => account.status === "no_balance").map(account => account.account);
    if (unanchored.length) items.push(["", `Accounts without a balance, so their gaps are not checked: ${unanchored.join(", ")}.`]);
    const cash = data.cash_ledger || {};
    if (cash.balance !== null && cash.balance !== undefined && cash.balance < 0) {
      items.push(["warning", `Cash balance is ${amount(cash.balance)}: more cash spent than recorded in. Record cash withdrawals as cash transfers in, or raise the opening balance.`]);
    }
    let spend = 0, uncategorised = 0;
    for (const row of data.rows || []) {
      if (row.internal || !["spend", "fee", "refund"].includes(row.flow_kind)) continue;
      const value = row.flow_kind === "refund" ? -Number(row.amount_eur || 0) : Number(row.amount_eur || 0);
      spend += value;
      if (row.category === "Uncategorized") uncategorised += value;
    }
    const share = spend > 0 ? uncategorised / spend * 100 : 0;
    if (share >= 1) items.push([share >= 10 ? "warning" : "", `${share.toFixed(0)}% of spending has no category (${amount(uncategorised)}): see To categorise.`]);
    list.innerHTML = items.map(([tone, text]) => `<li class="${tone}">${escape(text)}</li>`).join("");
    holder.hidden = !items.length;
    const count = node("expense-review-count");
    if (count) {count.textContent = String(items.length); count.hidden = !items.length;}
  }
  // To categorise: uncategorised spending grouped by the start of its merchant name,
  // which is also the text the saved rule looks for.
  let queueLimit = 8;
  const skippedMerchants = new Set();
  function merchantKey(raw) {
    const name = String(raw || "").toLowerCase().replace(/\s+/g, " ").trim().replace(/^(paypal|mgp|sumup|sq|zettle|sp|pp|nya)\s?\*\s?/, "");
    const words = name.split(" ");
    while (words.length > 1 && /^[\d.,:\/-]+$/.test(words[0])) words.shift();
    const kept = [];
    for (const word of words) {
      if (/[\d*]/.test(word) || kept.length === 3) break;
      kept.push(word);
    }
    return (kept.join(" ") || name).slice(0, 60);
  }
  const uncategorised = row => row.category === "Uncategorized" && !row.cash_id && !row.internal && ["spend", "fee"].includes(row.flow_kind);
  function queueGroups() {
    const groups = new Map();
    for (const row of data.rows || []) {
      if (!uncategorised(row)) continue;
      const key = merchantKey(row.merchant);
      if (skippedMerchants.has(key)) continue;
      const group = groups.get(key) || {key, name: row.merchant, rows: 0, amount: 0, sources: new Set(), latest: ""};
      group.rows += 1; group.amount += Number(row.amount_eur || 0); group.sources.add(row.source_label || row.source);
      if (row.date > group.latest) {group.latest = row.date; group.name = row.merchant;}
      groups.set(key, group);
    }
    return [...groups.values()].sort((a, b) => b.amount - a.amount);
  }
  function queuePreview(pattern) {
    const squeeze = value => String(value || "").toLowerCase().replace(/\s+/g, " ").trim();
    const text = squeeze(pattern);
    const found = text ? (data.rows || []).filter(row => uncategorised(row) && squeeze(row.merchant).includes(text)) : [];
    return `Matches ${found.length} rows without a category · ${amount(found.reduce((sum, row) => sum + Number(row.amount_eur || 0), 0))}`;
  }
  function renderQueue() {
    const holder = node("expense-queue");
    if (!holder) return;
    const groups = queueGroups();
    const rows = groups.reduce((sum, group) => sum + group.rows, 0);
    node("expense-queue-summary").textContent = groups.length
      ? `${groups.length} merchants · ${rows} rows · ${amount(groups.reduce((sum, group) => sum + group.amount, 0))}` : "";
    const categories = (data.categories || []).filter(name => !["Uncategorized", "Income", "Money received", "Credits"].includes(name));
    holder.innerHTML = groups.slice(0, queueLimit).map(group => `<form class="queue-item personal-ledger-form">
      <div class="queue-head personal-ledger-wide"><strong>${escape(group.name)}</strong><span class="subtle">${group.rows} rows</span><span class="subtle">${amount(group.amount)}</span><span class="subtle">${escape([...group.sources].join(", "))}</span><span class="subtle">latest ${escape(group.latest)}</span></div>
      <label>Category<select name="category" required><option value="">Choose a category</option>${categories.map(name => `<option value="${escape(name)}">${escape(name)}</option>`).join("")}</select></label>
      <label>Subcategory<input name="subcategory" maxlength="500"></label>
      <label>Merchant contains<input name="pattern" required maxlength="500" value="${escape(group.key)}"></label>
      <div class="queue-actions"><span class="subtle" data-queue-preview>${escape(queuePreview(group.key))}</span><button type="submit">Save rule</button><button type="button" data-queue-skip="${escape(group.key)}">Skip</button></div>
    </form>`).join("") || '<p class="empty-state">Every spending row has a category.</p>';
    const more = node("expense-queue-more");
    if (more) more.hidden = groups.length <= queueLimit;
  }
  // Groups: a card per group, its breakdown and transactions on demand.
  const openGroups = new Set();
  let rowDialogKey = "";
  const rowsByKey = () => new Map((data.rows || []).map(row => [rowKey(row), row]));
  function groupRowTable(group, keys, byKey, state, label) {
    const rows = keys.map(key => byKey.get(key)).filter(Boolean);
    if (!rows.length) return "";
    return `<div class="table-wrap"><table><thead><tr><th>Date</th><th>Merchant</th><th>Category</th><th>Amount EUR</th><th></th></tr></thead><tbody>${rows.map(row => `<tr>
      <td>${escape(row.date)}</td><td class="ta-l">${escape(row.merchant)}</td><td class="ta-l">${escape(row.category)}${row.subcategory ? ` / ${escape(row.subcategory)}` : ""}</td>
      <td>${amount(signed(row))}</td><td><button type="button" data-group-row="${escape(group.id)}" data-row-key="${escape(rowKey(row))}" data-row-state="${state}">${label}</button></td></tr>`).join("")}</tbody></table></div>`;
  }
  function groupDetail(group, byKey) {
    const share = value => group.spend_eur ? `${(value / group.spend_eur * 100).toFixed(1)}%` : "-";
    const removed = groupRowTable(group, group.exclude || [], byKey, "auto", "Put back");
    return `<div class="group-detail">
      <div class="group-tables">
        <table><thead><tr><th>Category</th><th>Rows</th><th>Spent</th><th>Share</th></tr></thead><tbody>${group.by_category.map(item => `<tr><td class="ta-l">${escape(item.category)}</td><td>${item.count}</td><td>${amount(item.amount_eur)}</td><td>${share(item.amount_eur)}</td></tr>`).join("") || '<tr><td colspan="4">No spending</td></tr>'}</tbody></table>
        <table><thead><tr><th>Money in</th><th>Rows</th><th>Amount EUR</th></tr></thead><tbody>${group.money_in.map(item => `<tr><td class="ta-l">${escape(item.label)}</td><td>${item.count}</td><td>${amount(item.amount_eur)}</td></tr>`).join("") || '<tr><td colspan="3">No money in</td></tr>'}</tbody></table>
      </div>
      ${groupRowTable(group, group.rows, byKey, "exclude", "Remove")}
      ${removed ? `<h4>Removed by hand</h4>${removed}` : ""}
    </div>`;
  }
  function renderGroups() {
    const holder = node("expense-groups");
    if (!holder) return;
    const byKey = rowsByKey();
    holder.innerHTML = (data.groups || []).map(group => {
      const open = openGroups.has(group.id);
      const period = group.start || group.end ? `${group.start || "…"} → ${group.end || "…"}` : "Pattern only";
      return `<article class="group-card">
        <div class="group-head">
          <button type="button" class="group-name" data-group-toggle="${escape(group.id)}" aria-expanded="${open}">${escape(group.name)}</button>
          <span class="subtle">${escape(period)}</span>${group.days ? `<span class="subtle">${group.days} days</span>` : ""}<span class="subtle">${group.count} transactions</span>
          <span class="group-actions"><button type="button" data-group-edit="${escape(group.id)}">Edit</button><button type="button" data-group-delete="${escape(group.id)}">Delete</button></span>
        </div>
        <div class="expense-summary group-figures">
          <div class="expense-item"><span>Spent</span><strong class="negative">${amount(group.spend_eur)}</strong></div>
          <div class="expense-item"><span>Money in</span><strong class="positive">${amount(group.income_eur + group.credits_eur)}</strong></div>
          <div class="expense-item"><span>Net</span><strong class="${group.net_eur < 0 ? "negative" : "positive"}">${amount(group.net_eur)}</strong></div>
          ${group.spend_per_day_eur === null ? "" : `<div class="expense-item"><span>Spent per day</span><strong>${amount(group.spend_per_day_eur)}</strong></div>`}
        </div>
        ${open ? groupDetail(group, byKey) : ""}
      </article>`;
    }).join("") || '<p class="empty-state">No groups yet: create one for a trip or a period away.</p>';
  }
  function openRowGroups(key) {
    const row = rowsByKey().get(key);
    if (!row) return;
    rowDialogKey = key;
    const action = (group, state, label) => `<button type="button" data-group-row="${escape(group.id)}" data-row-key="${escape(key)}" data-row-state="${state}">${label}</button>`;
    dialog("Groups of this transaction", `<p>${escape(row.merchant)} · ${escape(row.date)} · ${amount(signed(row))}</p>
      <div class="table-wrap"><table><thead><tr><th>Group</th><th>Contains it</th><th></th></tr></thead><tbody>${(data.groups || []).map(group => {
        const member = group.rows.includes(key);
        const manual = group.include.includes(key) || group.exclude.includes(key);
        return `<tr><td class="ta-l">${escape(group.name)}</td><td>${member ? "Yes" : "No"}${manual ? " (set by hand)" : ""}</td>
          <td>${member ? action(group, "exclude", "Remove") : action(group, "include", "Add")}${manual ? ` ${action(group, "auto", "Undo")}` : ""}</td></tr>`;
      }).join("") || '<tr><td colspan="3">No groups yet</td></tr>'}</tbody></table></div>`);
  }
  window.openExpenseGroup = (id = "") => {
    if (!data.categories) return;
    const group = (data.groups || []).find(item => item.id === id) || {exclude_categories: []};
    const choices = (data.categories || []).map(name => `<label class="personal-ledger-check"><input type="checkbox" name="exclude" value="${escape(name)}" ${group.exclude_categories.includes(name) ? "checked" : ""}>${escape(name)}</label>`).join("");
    dialog(id ? "Edit group" : "New group", `<form id="expense-group-form" class="personal-ledger-form">
      <label class="personal-ledger-wide">Name<input name="name" required maxlength="80" value="${escape(group.name)}"></label>
      <label>From<input name="start" type="date" value="${escape(group.start)}"></label>
      <label>To<input name="end" type="date" value="${escape(group.end)}"></label>
      <label class="personal-ledger-wide">Also include, on any date, transactions whose merchant, description or category matches<input name="match" maxlength="300" value="${escape(group.match)}"></label>
      <p class="subtle personal-ledger-wide">A regular expression, capitals ignored; separate alternatives with |, for example deposit|grant.</p>
      <fieldset class="personal-ledger-wide group-exclude"><legend>Leave out these categories within the dates</legend>${choices}</fieldset>
      <button type="submit">Save group</button></form>`);
    node("expense-group-form").onsubmit = async event => {
      event.preventDefault(); const button = event.submitter || event.target.querySelector('[type="submit"]'); button.disabled = true;
      const form = new FormData(event.target);
      try {
        await write({action:"save_group", id, name:form.get("name"), start:form.get("start"), end:form.get("end"), match:form.get("match"), exclude_categories:form.getAll("exclude")});
        node("personal-ledger-dialog").close();
      } catch (error) {node("personal-ledger-error").textContent = error.message;}
      finally {button.disabled = false;}
    };
  };
  // Month view: one calendar month of spending by category against a typical month,
  // the median of the twelve months before it, and against the budget set for each category.
  let monthShown = "";
  const monthOf = day => String(day || "").slice(0, 7);
  const shiftMonth = (key, step) => {
    const [year, month] = key.split("-").map(Number);
    const moved = new Date(year, month - 1 + step, 1);
    return `${moved.getFullYear()}-${String(moved.getMonth() + 1).padStart(2, "0")}`;
  };
  const median = values => {
    if (!values.length) return 0;
    const sorted = values.slice().sort((a, b) => a - b), half = Math.floor(sorted.length / 2);
    return sorted.length % 2 ? sorted[half] : (sorted[half - 1] + sorted[half]) / 2;
  };
  const emptyMonth = () => ({categories: new Map(), spend: 0, income: 0});
  function monthTotals() {
    const months = new Map();
    for (const row of data.rows || []) {
      const key = monthOf(row.date);
      if (row.internal || !key) continue;
      const month = months.get(key) || emptyMonth();
      if (["spend", "fee", "refund"].includes(row.flow_kind)) {
        const value = (row.flow_kind === "refund" ? -1 : 1) * Number(row.amount_eur || 0);
        month.categories.set(row.category, (month.categories.get(row.category) || 0) + value);
        month.spend += value;
      } else if (row.flow_kind === "income") {
        month.income += Number(row.amount_eur || 0);
      } else continue;
      months.set(key, month);
    }
    return months;
  }
  function usedBar(spent, target, kind, pace) {
    if (!target || target <= 0) return "";
    const share = spent / target;
    const tone = share > 1 ? "over" : kind === "budget" && pace !== null && share > pace + 0.1 ? "ahead" : "";
    const marker = pace === null ? "" : `<i style="left: ${(pace * 100).toFixed(1)}%"></i>`;
    return `<span class="month-bar ${tone}"><span style="width: ${(Math.max(0, Math.min(share, 1)) * 100).toFixed(1)}%"></span>${marker}</span>`
      + `<span>${Math.round(share * 100)}%</span> <span class="subtle">${kind === "budget" ? "of budget" : "of typical"}</span>`;
  }
  function renderMonth() {
    const title = node("expense-month-title"), body = node("expense-month-rows");
    if (!title || !body) return;
    const months = monthTotals(), today = localToday(), current = monthOf(today);
    const first = [...months.keys()].sort()[0] || current;
    if (!monthShown || monthShown > current) monthShown = current;
    if (monthShown < first) monthShown = first;
    const [year, month] = monthShown.split("-").map(Number);
    title.textContent = new Intl.DateTimeFormat((window.I18N && window.I18N.locale) || undefined, {month: "long", year: "numeric"}).format(new Date(year, month - 1, 1));
    document.querySelector('[data-month-step="-1"]').disabled = monthShown <= first;
    document.querySelector('[data-month-step="1"]').disabled = monthShown >= current;
    const shown = months.get(monthShown) || emptyMonth();
    const history = [];
    for (let step = 1; step <= 12 && shiftMonth(monthShown, -step) >= first; step++) history.push(months.get(shiftMonth(monthShown, -step)) || emptyMonth());
    // Fewer than three earlier months say little about a typical one.
    const typical = category => history.length < 3 ? null : median(history.map(item => category === null ? item.spend : item.categories.get(category) || 0));
    const days = new Date(year, month, 0).getDate();
    const pace = monthShown === current ? Number(today.slice(8, 10)) / days : null;
    node("expense-month-note").textContent = pace === null ? "" : `Day ${Number(today.slice(8, 10))} of ${days}`;
    const budgets = data.budgets || {}, budgetable = new Set(data.budget_categories || []);
    const budgetTotal = Object.values(budgets).reduce((sum, value) => sum + value, 0);
    const typicalTotal = typical(null), net = shown.income - shown.spend;
    node("expense-month-figures").innerHTML = [
      ["Spent", amount(shown.spend), "negative"],
      ["Typical month", typicalTotal === null ? "—" : amount(typicalTotal), ""],
      ...(budgetTotal ? [["Budgets", amount(budgetTotal), ""]] : []),
      ["Income", amount(shown.income), "positive"],
      ["Income − expenses", amount(net), net < 0 ? "negative" : "positive"],
    ].map(([label, value, tone]) => `<div class="expense-item"><span>${label}</span><strong class="${tone}">${value}</strong></div>`).join("");
    const categories = new Set([...shown.categories.keys(), ...Object.keys(budgets)]);
    history.forEach(item => item.categories.forEach((value, category) => {if (value > 0) categories.add(category);}));
    const lines = [...categories].map(category => ({category, spent: shown.categories.get(category) || 0, typical: typical(category), budget: budgets[category] || 0}))
      .filter(line => Math.abs(line.spent) >= 0.005 || (line.typical || 0) >= 0.005 || line.budget)
      .sort((a, b) => b.spent - a.spent || (b.typical || 0) - (a.typical || 0));
    const cell = value => value === null ? "—" : amount(value);
    body.innerHTML = lines.length ? `<tr class="month-total"><td class="ta-l">All spending</td><td>${amount(shown.spend)}</td><td>${cell(typicalTotal)}</td><td>${budgetTotal ? amount(budgetTotal) : "—"}</td><td class="month-used">${usedBar(shown.spend, typicalTotal, "typical", pace)}</td><td></td></tr>`
      + lines.map(line => `<tr><td class="ta-l">${escape(line.category)}</td><td>${amount(line.spent)}</td><td>${cell(line.typical)}</td><td>${line.budget ? amount(line.budget) : "—"}</td>
        <td class="month-used">${usedBar(line.spent, line.budget || line.typical, line.budget ? "budget" : "typical", pace)}</td>
        <td>${budgetable.has(line.category) ? `<button type="button" class="budget-edit" data-budget-edit="${escape(line.category)}">${line.budget ? "Edit budget" : "Set budget"}</button>` : ""}</td></tr>`).join("")
      : '<tr><td colspan="6">No spending recorded in this month</td></tr>';
  }
  function openBudget(category) {
    const current = (data.budgets || {})[category];
    dialog("Monthly budget", `<form id="expense-budget-form" class="personal-ledger-form">
      <p class="personal-ledger-wide"><strong>${escape(category)}</strong></p>
      <label class="personal-ledger-wide">Budget per month (EUR)<input name="amount" type="number" min="0" max="10000000" step="0.01" inputmode="decimal" value="${current ?? ""}"></label>
      <p class="subtle personal-ledger-wide">Leave it empty or at 0 to remove the budget.</p>
      <button type="submit">Save budget</button></form>`);
    node("expense-budget-form").onsubmit = async event => {
      event.preventDefault(); const button = event.submitter || event.target.querySelector('[type="submit"]'); button.disabled = true;
      try {
        await write({action:"save_budget", category, amount:new FormData(event.target).get("amount")});
        node("personal-ledger-dialog").close();
      } catch (error) {node("personal-ledger-error").textContent = error.message;}
      finally {button.disabled = false;}
    };
  }
  // Recurring payments: a merchant that charged about the same amount, about once a month,
  // in at least three of the six months before this one.
  function recurringPayments() {
    const current = monthOf(localToday());
    const earlier = new Set(Array.from({length: 6}, (_, index) => shiftMonth(current, -index - 1)));
    const merchants = new Map();
    for (const row of data.rows || []) {
      const month = monthOf(row.date);
      if (row.internal || row.cash_id || row.flow_kind !== "spend" || !(earlier.has(month) || month === current)) continue;
      const key = merchantKey(row.merchant);
      if (!key) continue;
      if (!merchants.has(key)) merchants.set(key, []);
      merchants.get(key).push(row);
    }
    const found = [];
    for (const charges of merchants.values()) {
      const months = new Set(charges.map(row => monthOf(row.date)));
      if ([...months].filter(month => earlier.has(month)).length < 3 || charges.length > months.size * 1.5) continue;
      const amounts = charges.map(row => Number(row.amount_eur || 0)), usual = median(amounts);
      if (usual <= 0 || amounts.filter(value => Math.abs(value - usual) <= usual * 0.2 + 0.5).length < amounts.length * 0.75) continue;
      const last = charges.reduce((latest, row) => row.date > latest.date ? row : latest);
      found.push({last, usual, months: months.size, yearly: usual * 12});
    }
    return found.sort((a, b) => b.yearly - a.yearly);
  }
  function renderRecurring() {
    const holder = node("expense-recurring");
    if (!holder) return;
    const items = recurringPayments();
    const total = items.reduce((sum, item) => sum + item.yearly, 0);
    node("expense-recurring-summary").textContent = items.length ? `${items.length} payments · ${amount(total)} per year` : "";
    holder.innerHTML = items.map(item => `<tr><td class="ta-l">${escape(item.last.merchant)}</td><td class="ta-l">${escape(item.last.category)}</td>
      <td>${amount(item.usual)}</td><td>${item.months}</td><td>${escape(item.last.date)}</td><td>${amount(item.yearly)}</td></tr>`).join("")
      || '<tr><td colspan="6">No recurring payments in the last six months</td></tr>';
  }
  // Tabs of the section; the last one opened is remembered.
  function showExpenseTab(key, focus = false) {
    const tabs = [...document.querySelectorAll("[data-expense-tab]")];
    if (!tabs.some(tab => tab.dataset.expenseTab === key)) key = "overview";
    for (const tab of tabs) {
      const active = tab.dataset.expenseTab === key;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
      if (active && focus) tab.focus();
    }
    document.querySelectorAll("[data-expense-panel]").forEach(panel => {panel.hidden = panel.dataset.expensePanel !== key;});
    try {localStorage.setItem("expenseTab", key);} catch {/* private mode */}
  }
  window.showExpenseTab = showExpenseTab;
  document.addEventListener("keydown", event => {
    const tab = event.target.closest?.("[data-expense-tab]");
    if (!tab || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    const tabs = [...document.querySelectorAll("[data-expense-tab]")], index = tabs.indexOf(tab);
    const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
    event.preventDefault();
    showExpenseTab(tabs[next].dataset.expenseTab, true);
  });
  try {showExpenseTab(localStorage.getItem("expenseTab") || "overview");} catch {showExpenseTab("overview");}
  function downloadRules() {
    const columns = ["priority", "enabled", "source", "match_field", "match_type", "pattern", "category", "subcategory", "merchant", "flow_kinds", "set_flow_kind"];
    const quote = String.fromCharCode(34);
    const cell = value => [quote, ",", "\n"].some(mark => value.includes(mark)) ? quote + value.split(quote).join(quote + quote) + quote : value;
    const text = [columns.join(","), ...(data.file_rules || []).map(rule => columns.map(column => cell(String(rule[column] ?? ""))).join(","))].join("\n") + "\n";
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([text], {type: "text/csv"}));
    link.download = "expense_category_rules.csv";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }
  document.addEventListener("change", event => {
    const select = event.target.closest('select[name="category"]');
    const input = select?.form?.querySelector('input[name="subcategory"]');
    if (input) input.setAttribute("list", subcategoryList(select.value));
  });
  document.addEventListener("input", event => {
    const input = event.target.closest('.queue-item input[name="pattern"]');
    if (input) input.form.querySelector("[data-queue-preview]").textContent = queuePreview(input.value);
  });
  document.addEventListener("submit", async event => {
    const form = event.target.closest(".queue-item");
    if (!form) return;
    event.preventDefault();
    const button = form.querySelector('[type="submit"]'); button.disabled = true;
    const values = new FormData(form);
    try {
      await write({action:"add_file_rule", pattern:values.get("pattern"), match_field:"merchant", match_type:"contains", category:values.get("category"), subcategory:values.get("subcategory")});
    } catch (error) {node("personal-ledger-status").textContent = error.message;}
    finally {button.disabled = false;}
  });
  async function write(payload) {
    const savedOwner = owner;
    const res = await fetch("/api/expenses", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({...payload, portfolio_id:savedOwner})});
    const result = await res.json();
    if (!res.ok) throw Error(result.error || "Could not save ledger change");
    if (owner !== savedOwner) return;
    data = result; onChange(result); renderAll();
    node("personal-ledger-status").textContent = "Saved";
    return result;
  }
  // Bulk CSV imports (balances, cash spending) go through the same ledger write.
  function importSummary(result) {
    const report = result.import_result || {};
    const counts = [["added", report.added], ["updated", report.updated], ["already there", report.unchanged]]
      .filter(([, count]) => count !== undefined).map(([label, count]) => `${count} ${label}`).join(", ");
    const skipped = (report.skipped || []).slice(0, 8).map(item => `line ${item.line}: ${item.reason}`).join("; ");
    const more = (report.skipped || []).length > 8 ? ` (+${report.skipped.length - 8} more)` : "";
    if (report.kind === "rules") return `Rules file replaced: ${report.added} rules`;
    return `${report.kind === "cash" ? "Cash expenses" : "Balances"} imported: ${counts || "nothing"}${skipped ? ` · skipped ${skipped}${more}` : ""}`;
  }
  document.addEventListener("change", async event => {
    const input = event.target.closest("input[data-ledger-import]");
    if (!input || !input.files?.length) return;
    const status = node(input.dataset.ledgerStatus) || node("personal-ledger-status");
    try {
      input.disabled = true;
      const result = await write({action: input.dataset.ledgerImport, csv: await input.files[0].text()});
      if (input.dataset.ledgerImport === "replace_file_rules") window.openCategoryRules();
      (node(input.dataset.ledgerStatus) || status).textContent = importSummary(result);
    } catch (error) {
      status.textContent = error.message;
    } finally {
      input.disabled = false; input.value = "";
    }
  });
  window.personalLedger = {
    async load(person, callback) {
      const request = ++sequence;
      if (owner !== person) {data = {}; node("personal-ledger-dialog").close();}
      owner = person; onChange = callback;
      node("personal-ledger-status").textContent = "Loading ledger…";
      try {
        const res = await fetch(`/api/expenses?person=${encodeURIComponent(person)}`);
        const result = await res.json();
        if (request !== sequence) return;
        if (!res.ok) throw Error(result.error || "Could not load cash ledger");
        data = result; callback(result); renderAll();
        node("personal-ledger-status").textContent = "";
      } catch (error) {
        if (request === sequence) node("personal-ledger-status").textContent = error.message;
      }
    }
  };
  window.openCashEntry = (id = null) => {
    if (!data.categories) return;
    const row = (data.cash_rows || []).find(item => item.cash_id === id) || {};
    const today = new Date();
    const localDate = `${today.getFullYear()}-${String(today.getMonth()+1).padStart(2,"0")}-${String(today.getDate()).padStart(2,"0")}`;
    dialog(id ? "Edit cash entry" : "Add cash entry", `<form id="cash-entry-form" class="personal-ledger-form">
      <label>Date<input name="date" type="date" required max="${localDate}" value="${escape(row.date || localDate)}"></label>
      <label>Direction<select name="flow_kind"><option value="spend">Expense</option><option value="income" ${row.flow_kind === "income" ? "selected" : ""}>Income</option><option value="transfer_in" ${row.cash_direction === "transfer_in" ? "selected" : ""}>Cash transfer in (not income)</option><option value="transfer_out" ${row.cash_direction === "transfer_out" ? "selected" : ""}>Cash transfer out (not expense)</option></select></label>
      <label>Amount EUR<input name="amount" type="number" min="0.01" step="0.01" required value="${escape(row.amount_eur || "")}"></label>
      <label>Merchant / payee<input name="merchant" required maxlength="500" value="${escape(row.merchant)}"></label>
      <label>Category<select name="category">${options(row.category || "Uncategorized")}</select></label>
      <label>Subcategory<input name="subcategory" maxlength="500" list="${subcategoryList(row.category || "Uncategorized")}" value="${escape(row.subcategory)}"></label>
      <label class="personal-ledger-wide">Description<input name="description" maxlength="500" value="${escape(row.description)}"></label>
      <button type="submit">Save cash entry</button></form>`);
    node("cash-entry-form").onsubmit = async event => {
      event.preventDefault(); const button = event.submitter || event.target.querySelector('[type="submit"]'); button.disabled = true;
      try {await write({...Object.fromEntries(new FormData(event.target)), action:"save_cash", id}); node("personal-ledger-dialog").close();}
      catch (error) {node("personal-ledger-error").textContent = error.message;}
      finally {button.disabled = false;}
    };
  };
  window.openCashOpeningBalance = () => {
    if (!data.categories) return;
    dialog("Cash opening balance", `<p class="subtle">Cash held before the first manual entry. This is not income.</p><form id="cash-opening-form" class="personal-ledger-form"><label>Opening EUR<input name="amount" type="number" min="0" max="1000000000" step="0.01" required value="${escape(data.cash_ledger?.opening_balance ?? "")}"></label><button type="submit">Save opening balance</button></form>`);
    node("cash-opening-form").onsubmit = async event => {
      event.preventDefault(); const button = event.submitter || event.target.querySelector('[type="submit"]'); button.disabled = true;
      try {await write({action:"opening_balance", amount:new FormData(event.target).get("amount")}); node("personal-ledger-dialog").close();}
      catch (error) {node("personal-ledger-error").textContent = error.message;}
      finally {button.disabled = false;}
    };
  };
  const localToday = () => {
    const today = new Date();
    return `${today.getFullYear()}-${String(today.getMonth()+1).padStart(2,"0")}-${String(today.getDate()).padStart(2,"0")}`;
  };
  // An account's end-of-day balance; it reconciles the account's movements since its previous balance.
  function openAccountBalance(account, id = "", current = "", day = "") {
    if (!data.categories) return;
    const today = localToday();
    dialog(id ? `Edit balance · ${account}` : `Balance · ${account}`, `<p class="subtle">The balance ${escape(account)} showed at the end of the day (EUR, negative when overdrawn). Money the imported movements do not explain since the previous balance becomes Calculated expenses or Calculated income, provided imported statements cover the whole period.</p><form id="account-balance-form" class="personal-ledger-form"><label>Date<input name="date" type="date" required max="${today}" value="${escape(day || today)}"></label><label>Balance EUR<input name="amount" type="number" min="-1000000000" max="1000000000" step="0.01" required value="${escape(current)}"></label><button type="submit">Save balance</button></form>`);
    node("account-balance-form").onsubmit = async event => {
      event.preventDefault(); const button = event.submitter || event.target.querySelector('[type="submit"]'); button.disabled = true;
      const form = new FormData(event.target);
      try {await write({action:"save_balance", account, id, amount:form.get("amount"), date:form.get("date")}); node("personal-ledger-dialog").close();}
      catch (error) {node("personal-ledger-error").textContent = error.message;}
      finally {button.disabled = false;}
    };
  }
  function openCategory(id) {
    const row = (data.rows || []).find(item => item.movement_id === id);
    if (!row) return;
    dialog("Set transaction category", `<p>${escape(row.merchant)} · ${escape(row.source_label)} · ${escape(row.date)}</p>
      <form id="category-entry-form" class="personal-ledger-form">
      <label class="personal-ledger-wide">Transaction type (explicit correction)<select name="flow_kind">${[["spend","Expense"],["income","Income"],["credit","Refund / credit"],["refund","Refund of an expense"],["personal_transfer","Own-account transfer"],["top_up","Money in from own account"],["investment","Investment"],["cash_withdrawal","Cash withdrawal"],["fee","Bank fee"]].map(([kind,label])=>`<option value="${kind}" ${row.flow_kind===kind?"selected":""}>${label}</option>`).join("")}</select></label>
      <label>Category<select name="category">${options(row.category)}</select></label>
      <label>Subcategory<input name="subcategory" maxlength="500" list="${subcategoryList(row.category)}" value="${escape(row.subcategory)}"></label>
      <label class="personal-ledger-wide personal-ledger-check"><input name="learn" type="checkbox" checked>Use for the same merchant, source and direction</label>
      <label class="personal-ledger-wide personal-ledger-check"><input name="include_past" type="checkbox" checked>Also apply to matching past transactions (individual overrides stay unchanged)</label>
      <p class="subtle personal-ledger-wide">Changing the category alone never changes direction. A transaction-type correction applies only to this row and disables rule learning for this save.</p>
      <button type="submit">Save category</button></form>`);
    node("category-entry-form").onsubmit = async event => {
      event.preventDefault(); const button = event.submitter || event.target.querySelector('[type="submit"]'); button.disabled = true;
      const form = new FormData(event.target);
      try {await write({action:"category", movement_id:id, category:form.get("category"), subcategory:form.get("subcategory"), flow_kind:form.get("flow_kind"), learn:form.has("learn"), include_past:form.has("include_past")}); node("personal-ledger-dialog").close();}
      catch (error) {node("personal-ledger-error").textContent = error.message;}
      finally {button.disabled = false;}
    };
  }
  window.openNewCategory = () => {
    if (!data.categories) return;
    dialog("Create category", `<form id="new-category-form" class="personal-ledger-form"><label class="personal-ledger-wide">Category name<input name="name" required maxlength="80" autocomplete="off"></label><button type="submit">Create category</button></form>`);
    node("new-category-form").onsubmit = async event => {
      event.preventDefault(); const button = event.submitter; button.disabled = true;
      try {await write({action:"add_category", name:new FormData(event.target).get("name")}); node("personal-ledger-dialog").close();}
      catch (error) {node("personal-ledger-error").textContent = error.message;}
      finally {button.disabled = false;}
    };
  };
  window.openCategoryRules = () => {
    const fileRules = data.file_rules || [];
    dialog("Category rules", `<h3>Rules file</h3>
      <p class="subtle">Each transaction takes the category, subcategory and, when a rule sets one, the type of the first rule it matches, in priority order. Rules apply to past and future imports alike. Rules saved from To categorise get priorities from 500 to 899.</p>
      <div class="personal-ledger-toolbar"><button type="button" data-file-rule-download>Download CSV</button>
        <label class="ledger-import">Replace rules file <span class="subtle">CSV with the downloaded columns</span><input type="file" accept=".csv,text/csv" data-ledger-import="replace_file_rules" data-ledger-status="rules-import-status"></label>
        <span id="rules-import-status" class="subtle" role="status"></span></div>
      <div class="table-wrap"><table><thead><tr><th>Priority</th><th>Matches</th><th>Category</th><th>Transaction type</th><th></th></tr></thead><tbody>${fileRules.map((rule, index) => `<tr${rule.enabled === "0" ? ' class="rule-off"' : ""}><td>${escape(rule.priority)}</td><td class="ta-l">${escape(rule.match_field)} ${escape(rule.match_type)} <code>${escape(rule.pattern)}</code>${rule.source && rule.source !== "all" ? ` · ${escape(rule.source)}` : ""}</td><td class="ta-l">${escape(rule.category)}${rule.subcategory ? ` / ${escape(rule.subcategory)}` : ""}</td><td>${rule.flow_kinds ? escape(rule.flow_kinds) : "Any"}${rule.set_flow_kind ? ` → ${escape(rule.set_flow_kind)}` : ""}</td><td><button type="button" data-file-rule-delete="${index}">Remove</button></td></tr>`).join("") || '<tr><td colspan="5">No rules file yet</td></tr>'}</tbody></table></div>
      <h3>Learned rules</h3><p class="subtle">Rules match exact merchant names after ignoring capitalization and repeated spaces, within the same source and direction. Individual transaction overrides take priority. Removing a rule restores imported categories except individual overrides.</p>
      <div class="table-wrap"><table><thead><tr><th>Source / direction</th><th>Merchant</th><th>Category</th><th>Scope</th><th></th></tr></thead><tbody>${(data.rules || []).map((rule, index) => `<tr><td>${escape(rule.source)} / ${escape(rule.flow_kind)}</td><td>${escape(rule.merchant)}</td><td>${escape(rule.category)}${rule.subcategory ? ` / ${escape(rule.subcategory)}` : ""}</td><td>${rule.after_id ? "Future imports" : "Past and future"}</td><td><button type="button" data-rule-delete="${index}">Remove</button></td></tr>`).join("") || '<tr><td colspan="5">No learned rules yet</td></tr>'}</tbody></table></div>`);
  };
  document.addEventListener("click", async event => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.expenseTab) return showExpenseTab(button.dataset.expenseTab);
    if (button.dataset.monthStep) {monthShown = shiftMonth(monthShown, Number(button.dataset.monthStep)); return renderMonth();}
    if (button.dataset.budgetEdit) return openBudget(button.dataset.budgetEdit);
    if (button.dataset.categoryEdit) return openCategory(Number(button.dataset.categoryEdit));
    if (button.dataset.cashEdit) return window.openCashEntry(button.dataset.cashEdit);
    if (button.dataset.balanceAccount) return openAccountBalance(button.dataset.balanceAccount, button.dataset.balanceEdit || "", button.dataset.balanceAmount || "", button.dataset.balanceDate || "");
    if (button.dataset.groupToggle) {
      const id = button.dataset.groupToggle;
      if (openGroups.has(id)) openGroups.delete(id); else openGroups.add(id);
      return renderGroups();
    }
    if (button.dataset.groupEdit) return window.openExpenseGroup(button.dataset.groupEdit);
    if (button.dataset.groupPick) return openRowGroups(button.dataset.groupPick);
    if (button.dataset.queueSkip !== undefined) {skippedMerchants.add(button.dataset.queueSkip); return renderQueue();}
    if (button.id === "expense-queue-more") {queueLimit += 8; return renderQueue();}
    if (button.dataset.fileRuleDownload !== undefined) return downloadRules();
    try {
      if (button.dataset.balanceDelete && confirm("Remove this balance?")) {
        button.disabled = true; await write({action:"delete_balance", id:button.dataset.balanceDelete});
      }
      if (button.dataset.cashDelete && confirm("Delete this manual cash entry?")) {
        button.disabled = true; await write({action:"delete_cash", id:button.dataset.cashDelete});
      }
      if (button.dataset.groupDelete && confirm("Delete this group? Its transactions stay as they are.")) {
        button.disabled = true; await write({action:"delete_group", id:button.dataset.groupDelete});
      }
      if (button.dataset.groupRow) {
        button.disabled = true;
        await write({action:"group_row", id:button.dataset.groupRow, row:button.dataset.rowKey, state:button.dataset.rowState});
        if (node("personal-ledger-dialog").open && rowDialogKey === button.dataset.rowKey) openRowGroups(rowDialogKey);
      }
      if (button.dataset.fileRuleDelete !== undefined && confirm("Remove this rule from the rules file?")) {
        button.disabled = true; const index = Number(button.dataset.fileRuleDelete);
        await write({action:"delete_file_rule", index, pattern:(data.file_rules || [])[index]?.pattern || ""}); window.openCategoryRules();
      }
      if (button.dataset.ruleDelete !== undefined && confirm("Remove this category rule?")) {
        button.disabled = true; const rule = data.rules[Number(button.dataset.ruleDelete)];
        await write({action:"delete_rule", ...rule}); window.openCategoryRules();
      }
    } catch (error) {
      node("personal-ledger-status").textContent = error.message;
      node("personal-ledger-error").textContent = error.message;
    } finally {button.disabled = false;}
  });
})();
