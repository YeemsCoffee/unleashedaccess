/* Chart hover: crosshair + tooltip from each hit rect's data-tip. */
(function () {
  "use strict";
  document.querySelectorAll(".chart").forEach(function (chart) {
    var svg = chart.querySelector("svg");
    var tip = chart.querySelector(".tip");
    var cross = svg.querySelector(".crosshair");

    function show(hit) {
      var vb = svg.viewBox.baseVal;
      var scale = svg.getBoundingClientRect().width / vb.width;
      var x = parseFloat(hit.dataset.x), y = parseFloat(hit.dataset.y);
      tip.textContent = hit.dataset.tip;
      tip.hidden = false;
      var left = Math.max(80, Math.min(x * scale, chart.clientWidth - 80));
      tip.style.left = left + "px";
      tip.style.top = (y * scale) + "px";
      if (!hit.dataset.nocross) {
        cross.setAttribute("x1", x);
        cross.setAttribute("x2", x);
        cross.setAttribute("visibility", "visible");
      }
    }
    function hide() {
      tip.hidden = true;
      cross.setAttribute("visibility", "hidden");
    }
    svg.querySelectorAll(".hit").forEach(function (hit) {
      hit.addEventListener("mouseenter", function () { show(hit); });
      hit.addEventListener("touchstart", function () { show(hit); }, { passive: true });
    });
    svg.addEventListener("mouseleave", hide);
  });
})();

/* A form that changes something is sent once, so a double click can't, say, start two
   production orders. (Buttons that only look something up, formmethod="get", don't count.) */
(function () {
  "use strict";
  var forms = document.querySelectorAll('form[method="post"]');
  forms.forEach(function (form) {
    form.addEventListener("submit", function (e) {
      if (e.submitter && e.submitter.getAttribute("formmethod") === "get") return;
      if (form.dataset.sent) { e.preventDefault(); return; }
      form.dataset.sent = "1";
    });
  });
  window.addEventListener("pageshow", function () {  // back button: the form can be sent again
    forms.forEach(function (form) { delete form.dataset.sent; });
  });
})();

/* Yields as the quantity made is typed, on the page that completes a production order:
   each [data-yield] shows made x data-num / data-den; [data-flag] ones go red under 95%. */
(function () {
  "use strict";
  var made = document.getElementById("made");
  if (!made) return;
  var outs = document.querySelectorAll("[data-yield]"), used = document.querySelectorAll("[data-used]");
  function show() {
    var m = parseFloat(made.value);
    // A component nothing weighs is used at the recipe's rate: data-per x made.
    used.forEach(function (out) {
      var v = m > 0 ? m * parseFloat(out.dataset.per) : NaN;
      out.textContent = isFinite(v) ? String(Math.round(v * 10000) / 10000) : "—";
    });
    outs.forEach(function (out) {
      var num = parseFloat(out.dataset.num), den = parseFloat(out.dataset.den);
      var v = m > 0 && num > 0 && den > 0 ? m * num / den : NaN;
      out.textContent = isFinite(v) ? (v * 100).toFixed(1) + "%" : "—";
      if (out.hasAttribute("data-flag")) out.classList.toggle("over", isFinite(v) && v < 0.95);
    });
  }
  made.addEventListener("input", show);
  show();
})();

/* Batches made, on the same page: more rows on request, and their total against the
   quantity made (red until they match). */
(function () {
  "use strict";
  var body = document.querySelector("[data-batches]");
  if (!body) return;
  var made = document.getElementById("made");
  var total = document.querySelector("[data-batch-total]");
  var add = document.querySelector("[data-add-batch]");
  function sum() {
    var t = 0, rows = 0, blank = 0;
    body.querySelectorAll("tr").forEach(function (row) {
      var number = row.querySelector('[name="batch_number"]').value.trim();
      var qty = row.querySelector('[name="batch_qty"]').value.trim();
      if (!number && !qty) return;
      rows += 1;
      if (qty) t += parseFloat(qty) || 0; else blank += 1;
    });
    var m = parseFloat(made.value);
    if (rows === 1 && blank === 1 && m > 0) t = m;  // a lone batch without a quantity is all of it
    total.textContent = rows ? String(Math.round(t * 10000) / 10000) : "—";
    total.classList.toggle("over", rows > 0 && !(Math.abs(t - m) <= 0.0051));
  }
  add.hidden = false;
  add.addEventListener("click", function () {
    var row = body.querySelector("tr:last-child").cloneNode(true);
    row.querySelectorAll("input").forEach(function (input) { input.value = ""; });
    body.appendChild(row);
    row.querySelector("input").focus();
  });
  body.addEventListener("input", sum);
  made.addEventListener("input", sum);
  sum();
})();

/* Rows added without saving first, from the page's <template>s: steps on a maintenance
   task, and steps and their fields on an operating procedure. In a template, __I__
   becomes the new row's number (from 0), __N__ its position (from 1) and __J__ a field's
   number; the hidden count beside them says how many rows the form sends. */
function fromTemplate(id, values) {
  "use strict";
  var html = document.getElementById(id).innerHTML;
  Object.keys(values).forEach(function (k) { html = html.split(k).join(values[k]); });
  var holder = document.createElement("template");
  holder.innerHTML = html.trim();
  return holder.content.firstElementChild;
}

// A task's hazards: rows are added without saving, like its steps.
(function () {
  "use strict";
  var count = document.querySelector("[data-hazard-count]");
  if (!count) return;
  var list = document.querySelector("[data-hazards]"), add = document.querySelector("[data-add-hazard]");
  var max = +count.dataset.max;
  add.hidden = false;
  add.disabled = +count.value >= max;
  add.addEventListener("click", function () {
    var i = +count.value;
    if (i >= max) return;
    var row = fromTemplate("hazard-template", { __I__: i });
    list.appendChild(row);
    count.value = i + 1;
    add.disabled = i + 1 >= max;
    row.querySelector("input").focus();
  });
})();

// A task is due by time or by usage: only the chosen one's fields show.
(function () {
  "use strict";
  var choices = document.querySelectorAll("[data-schedule-by]");
  if (!choices.length) return;
  function show() {
    var by = "time";
    choices.forEach(function (c) { if (c.checked) by = c.value; });
    document.querySelectorAll("[data-schedule]").forEach(function (el) { el.hidden = el.dataset.schedule !== by; });
  }
  choices.forEach(function (c) { c.addEventListener("change", show); });
  show();
})();

(function () {
  "use strict";
  var count = document.querySelector("[data-op-count]");
  if (!count) return;
  var list = document.querySelector("[data-ops]"), add = document.querySelector("[data-add-op]");
  var max = +count.dataset.max;
  add.hidden = false;
  add.disabled = +count.value >= max;
  function addRow() {
    var i = +count.value;
    if (i >= max) return null;
    var row = fromTemplate("op-template", { __I__: i, __N__: i + 1 });
    list.appendChild(row);
    count.value = i + 1;
    add.disabled = i + 1 >= max;
    return row;
  }
  add.addEventListener("click", function () {
    var row = addRow();
    if (row) row.querySelector("input").focus();
  });
  // A task's form can start from another task's steps: they replace any typed so far.
  var copy = document.querySelector("[data-copy-steps]"), data = document.getElementById("step-sources");
  if (!copy || !data) return;
  var sources = JSON.parse(data.textContent);
  copy.addEventListener("change", function () {
    var steps = sources[+copy.value];
    if (!steps) return;
    var typed = Array.prototype.some.call(list.querySelectorAll("input[name^='op-text-']"),
                                          function (el) { return el.value.trim(); });
    if (typed && !confirm("Replace the steps typed here with these?")) { copy.value = ""; return; }
    list.innerHTML = "";
    count.value = 0;
    steps.concat([{ text: "", minutes: null }]).forEach(function (op) {
      var row = addRow();
      if (!row) return;
      row.querySelector("input[name^='op-text-']").value = op.text;
      row.querySelector("input[name^='op-minutes-']").value = op.minutes == null ? "" : op.minutes;
    });
    copy.value = "";
  });
})();

(function () {
  "use strict";
  var count = document.querySelector("[data-step-count]");
  if (!count) return;
  var form = count.form, steps = form.querySelector("[data-steps]");
  var addStep = form.querySelector("[data-add-step]");
  var maxSteps = +count.dataset.maxSteps, maxFields = +count.dataset.maxFields;

  function refresh() {
    addStep.disabled = +count.value >= maxSteps;
    form.querySelectorAll("[data-step]").forEach(function (step) {
      var button = step.querySelector("[data-add-field]");
      button.hidden = false;
      button.disabled = +step.querySelector("[data-field-count]").value >= maxFields;
    });
  }

  addStep.hidden = false;
  addStep.addEventListener("click", function () {
    var i = +count.value;
    if (i >= maxSteps) return;
    var step = fromTemplate("proc-step-template", { __I__: i, __N__: i + 1 });
    steps.appendChild(step);
    count.value = i + 1;
    refresh();
    step.querySelector('[name="name-' + i + '"]').focus();
  });
  // Pictures chosen for a step: shown straight away, and made smaller (at most 1600 px on a
  // side, as JPEG) so that saving several phone photos stays well under the upload limit.
  // GIFs are sent as they are (they may move). Save waits until they're ready.
  var save = form.querySelector("button.btn-primary"), shrinking = 0;
  var MAX_SIDE = 1600, SMALL_ENOUGH = 1024 * 1024;
  function shrink(file) {
    return new Promise(function (resolve) {
      if (!/^image\/(jpeg|png|webp)$/.test(file.type)) { resolve(file); return; }
      var url = URL.createObjectURL(file), img = new Image();
      img.onload = function () {
        URL.revokeObjectURL(url);
        var scale = Math.min(1, MAX_SIDE / Math.max(img.naturalWidth, img.naturalHeight));
        if (scale === 1 && file.size <= SMALL_ENOUGH) { resolve(file); return; }
        var canvas = document.createElement("canvas");
        canvas.width = Math.round(img.naturalWidth * scale);
        canvas.height = Math.round(img.naturalHeight * scale);
        var ctx = canvas.getContext("2d");
        ctx.fillStyle = "#fff";  // a see-through PNG goes on white
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
        canvas.toBlob(function (blob) {
          resolve(blob && blob.size < file.size
            ? new File([blob], file.name.replace(/\.[^.]*$/, "") + ".jpg", { type: "image/jpeg" }) : file);
        }, "image/jpeg", 0.85);
      };
      img.onerror = function () { URL.revokeObjectURL(url); resolve(file); };
      img.src = url;
    });
  }
  form.addEventListener("change", function (e) {
    var input = e.target;
    if (!input.matches("[data-picture-input]")) return;
    var preview = input.parentNode.querySelector("[data-picture-preview]");
    preview.textContent = "";
    shrinking += 1;
    save.disabled = true;
    Promise.all(Array.prototype.map.call(input.files, shrink)).then(function (files) {
      if (window.DataTransfer) {
        var picked = new DataTransfer();
        files.forEach(function (f) { picked.items.add(f); });
        input.files = picked.files;
      }
      files.forEach(function (f) {
        var img = document.createElement("img");
        img.src = URL.createObjectURL(f);
        img.alt = f.name;
        preview.appendChild(img);
      });
    }).finally(function () {
      shrinking -= 1;
      save.disabled = shrinking > 0;
    });
  });

  form.addEventListener("click", function (e) {
    var button = e.target.closest("[data-add-field]");
    if (!button) return;
    var step = button.closest("[data-step]"), fields = step.querySelector("[data-field-count]");
    var j = +fields.value;
    if (j >= maxFields) return;
    var row = fromTemplate("proc-field-template", { __I__: step.dataset.step, __J__: j });
    step.querySelector("[data-fields]").appendChild(row);
    fields.value = j + 1;
    refresh();
    row.querySelector('[name$="-label"]').focus();
  });
  refresh();
})();

/* Maintenance calendar: click a day to add a task due then; drag a task's due date to
   another day to move it. Pointer events, so a mouse and a finger both work. */
(function () {
  "use strict";
  var cal = document.querySelector("[data-calendar]");
  if (!cal) return;
  var errorBox = document.querySelector(".cal-error");
  var drag = null, swallowClick = false;

  function dayAt(x, y) {
    var el = document.elementFromPoint(x, y);
    var day = el && el.closest ? el.closest(".cal-day") : null;
    return day && cal.contains(day) ? day : null;
  }
  function unmark() {
    cal.querySelectorAll(".cal-drop").forEach(function (d) { d.classList.remove("cal-drop"); });
  }
  function stop() {
    if (!drag) return;
    if (drag.ghost) drag.ghost.remove();
    drag.entry.classList.remove("cal-dragging");
    document.body.classList.remove("cal-is-dragging");
    unmark();
    drag = null;
  }
  function problem(message) {
    errorBox.textContent = "! " + message;
    errorBox.hidden = false;
  }

  cal.addEventListener("pointerdown", function (e) {
    var entry = e.target.closest(".cal-movable");
    if (!entry || e.button !== 0) return;
    drag = { entry: entry, x: e.clientX, y: e.clientY, pointer: e.pointerId, started: false };
  });
  document.addEventListener("pointermove", function (e) {
    if (!drag || e.pointerId !== drag.pointer) return;
    if (!drag.started) {
      if (Math.abs(e.clientX - drag.x) + Math.abs(e.clientY - drag.y) < 6) return;  // still a click
      drag.started = true;
      drag.ghost = drag.entry.cloneNode(true);
      drag.ghost.classList.add("cal-ghost");
      drag.ghost.style.width = drag.entry.getBoundingClientRect().width + "px";
      document.body.appendChild(drag.ghost);
      drag.entry.classList.add("cal-dragging");
      document.body.classList.add("cal-is-dragging");
    }
    e.preventDefault();
    drag.ghost.style.left = (e.clientX + 6) + "px";
    drag.ghost.style.top = (e.clientY + 6) + "px";
    unmark();
    var day = dayAt(e.clientX, e.clientY);
    if (day) day.classList.add("cal-drop");
  });
  document.addEventListener("pointerup", function (e) {
    if (!drag || e.pointerId !== drag.pointer) return;
    if (!drag.started) { drag = null; return; }  // a click: open the task
    var entry = drag.entry, day = dayAt(e.clientX, e.clientY);
    stop();
    swallowClick = true;  // the click that ends a drag doesn't open the task
    setTimeout(function () { swallowClick = false; }, 0);
    if (day && day.dataset.date !== entry.dataset.due) move(entry, day);
  });
  document.addEventListener("pointercancel", stop);
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") stop(); });

  function move(entry, day) {
    var from = entry.parentNode, next = entry.nextSibling;
    day.appendChild(entry);
    entry.classList.add("cal-saving");
    function undo(message) {
      from.insertBefore(entry, next);
      entry.classList.remove("cal-saving");
      problem(message);
    }
    fetch(entry.dataset.moveUrl, {
      method: "POST", credentials: "same-origin", headers: { "Accept": "application/json" },
      body: new URLSearchParams({ from: entry.dataset.due, to: day.dataset.date })
    }).then(function (r) {
      var json = (r.headers.get("Content-Type") || "").indexOf("application/json") === 0;
      if (!json) return undo("You may have been signed out. Reload the page and try again.");
      return r.json().then(function (body) {
        if (r.ok && body.ok) window.location.reload();
        else undo(body.message || "Couldn't move it.");
      });
    }).catch(function () { undo("Couldn't reach the server. Check the connection and try again."); });
  }

  cal.addEventListener("click", function (e) {
    if (swallowClick) { e.preventDefault(); return; }
    if (e.target.closest("a")) return;  // a task, or a day's +
    var day = e.target.closest(".cal-day");
    if (day && day.dataset.newUrl) window.location.href = day.dataset.newUrl;
  });
})();

/* On narrow screens the tab rows scroll sideways: bring the open tab into view. */
(function () {
  "use strict";
  document.querySelectorAll(".dash-nav").forEach(function (nav) {
    var active = nav.querySelector("a.active");
    if (active && nav.scrollWidth > nav.clientWidth) {
      nav.scrollLeft = active.offsetLeft - (nav.clientWidth - active.offsetWidth) / 2;
    }
  });
})();

/* Locations list: collapse a location to hide everything under it. Remembered in this
   browser only; the list shows in full without it. */
(function () {
  "use strict";
  var table = document.querySelector("[data-loc-table]");
  if (!table) return;
  var KEY = "yeems.locations.collapsed", rows = {}, parent = {}, collapsed;
  table.querySelectorAll("tr[data-loc]").forEach(function (tr) {
    rows[tr.dataset.loc] = tr;
    parent[tr.dataset.loc] = tr.dataset.parent;
  });
  try { collapsed = new Set(JSON.parse(localStorage.getItem(KEY) || "[]")); } catch (e) { collapsed = new Set(); }
  function save() {
    try { localStorage.setItem(KEY, JSON.stringify(Array.from(collapsed))); } catch (e) { /* not kept */ }
  }
  function folded(id) {  // is one of the locations above it collapsed?
    for (var p = parent[id], seen = 0; p && seen < 100; p = parent[p], seen++) {
      if (collapsed.has(p)) return true;
    }
    return false;
  }
  function below(id) {  // how many locations are under it, at any depth
    return Object.keys(parent).filter(function (other) {
      for (var p = parent[other], seen = 0; p && seen < 100; p = parent[p], seen++) { if (p === id) return true; }
      return false;
    }).length;
  }
  function apply() {
    Object.keys(rows).forEach(function (id) {
      var tr = rows[id], button = tr.querySelector("[data-toggle-loc]");
      tr.hidden = folded(id);
      if (!button) return;
      var open = !collapsed.has(id), name = tr.querySelector("a").textContent;
      button.setAttribute("aria-expanded", open ? "true" : "false");
      button.setAttribute("aria-label", (open ? "Collapse " : "Expand ") + name);
      var count = tr.querySelector(".loc-hidden-count");
      if (!open && !count) {
        count = document.createElement("span");
        count.className = "loc-hidden-count muted small";
        var n = below(id);
        count.textContent = "+" + n + " under it";
        tr.querySelector("a").after(count);
      } else if (open && count) {
        count.remove();
      }
    });
  }
  table.addEventListener("click", function (e) {
    var button = e.target.closest("[data-toggle-loc]");
    if (!button) return;
    var id = button.closest("tr").dataset.loc;
    if (collapsed.has(id)) collapsed.delete(id); else collapsed.add(id);
    save();
    apply();
  });
  table.querySelectorAll("[data-toggle-loc]").forEach(function (b) { b.hidden = false; });
  var all = document.querySelector("[data-fold-all]");
  if (all) {
    all.hidden = false;
    all.addEventListener("click", function (e) {
      var which = e.target.closest("[data-fold]");
      if (!which) return;
      collapsed = new Set();
      if (which.dataset.fold === "collapse") {
        table.querySelectorAll("[data-toggle-loc]").forEach(function (b) { collapsed.add(b.closest("tr").dataset.loc); });
      }
      save();
      apply();
    });
  }
  // Ids no longer in the list (deleted locations) are forgotten.
  collapsed.forEach(function (id) { if (!rows[id]) collapsed.delete(id); });
  apply();
})();

/* A location dropdown that narrows an equipment dropdown (data-narrows="<its name>") to the
   equipment installed there or under it. With no location chosen, all equipment shows. */
(function () {
  "use strict";
  document.querySelectorAll("select[data-narrows]").forEach(function (where) {
    var form = where.form, what = form.querySelector("select[name='" + where.dataset.narrows + "']");
    var note = form.querySelector("[data-narrow-note]");
    if (!what) return;
    function narrow() {
      var at = where.value, shown = 0;
      Array.prototype.forEach.call(what.options, function (opt) {
        if (!opt.value) return;
        var here = !at || (opt.dataset.under || "").split(" ").indexOf(at) !== -1;
        opt.hidden = !here;
        opt.disabled = !here;
        if (here) shown++;
      });
      if (what.selectedOptions[0] && what.selectedOptions[0].disabled) what.value = "";
      if (note && at) {
        note.textContent = shown ? shown + " piece" + (shown === 1 ? "" : "s") + " of equipment at " +
          where.selectedOptions[0].textContent.trim() + " or under it."
          : "No equipment installed at " + where.selectedOptions[0].textContent.trim() + ": the work order is for the location itself.";
      }
      what.disabled = !!at && !shown;
    }
    where.addEventListener("change", narrow);
    // Picking equipment with no location chosen fills in where it's installed.
    what.addEventListener("change", function () {
      var opt = what.selectedOptions[0];
      var installed = opt && opt.dataset.under ? opt.dataset.under.split(" ")[0] : "";
      if (!where.value && installed) { where.value = installed; where.dispatchEvent(new Event("change")); }
    });
    narrow();
  });
})();

/* A location dropdown (data-cascade) picked a level at a time: the top-level locations, then
   the ones under the chosen one, and so on, stopping wherever wanted. The original dropdown,
   hidden, keeps the deepest one chosen and is what the form sends. */
(function () {
  "use strict";
  document.querySelectorAll("select[data-cascade]").forEach(function (original) {
    var levels = original.parentNode.querySelector("[data-cascade-levels]");
    if (!levels) return;
    var parent = {}, name = {}, kids = {}, ours = false;
    Array.prototype.forEach.call(original.options, function (opt) {
      if (!opt.value) return;
      parent[opt.value] = opt.dataset.parent || "";
      name[opt.value] = opt.dataset.name || opt.textContent.trim();
      (kids[parent[opt.value]] = kids[parent[opt.value]] || []).push(opt.value);
    });
    // A location whose parent isn't in the list is picked from the top.
    Object.keys(parent).forEach(function (id) {
      var p = parent[id];
      if (p && !(p in parent)) {
        kids[p].splice(kids[p].indexOf(id), 1);
        (kids[""] = kids[""] || []).push(id);
        parent[id] = "";
      }
    });
    function chain(id) {  // from the top down to `id`
      var path = [];
      for (var at = id, n = 0; at && n < 100; at = parent[at], n++) path.unshift(at);
      return path;
    }
    function build(value) {
      var path = chain(value), above = "";
      levels.innerHTML = "";
      for (var depth = 0; depth < 100; depth++) {
        var choices = kids[above] || [];
        if (!choices.length) break;
        var select = document.createElement("select");
        select.dataset.depth = depth;
        select.setAttribute("aria-label", depth ? "Under " + name[above] : "Location");
        select.add(new Option(depth ? "Anywhere in " + name[above] : "Choose…", ""));
        choices.forEach(function (id) { select.add(new Option(name[id], id)); });
        select.value = path[depth] || "";
        levels.appendChild(select);
        if (!path[depth]) break;
        above = path[depth];
      }
    }
    levels.addEventListener("change", function (e) {
      var depth = +e.target.dataset.depth;
      var value = e.target.value || (depth ? levels.children[depth - 1].value : "");
      original.value = value;
      build(value);
      ours = true;
      original.dispatchEvent(new Event("change"));
      ours = false;
      var next = levels.children[depth + 1] || levels.children[depth];
      if (next) next.focus();
    });
    original.addEventListener("change", function () { if (!ours) build(original.value); });
    original.hidden = true;
    levels.hidden = false;
    build(original.value);
  });
})();

/* Sales and purchase order forms: product lines added and removed without saving first,
   a product's default price filled in when it's picked (unless one's typed), and line totals
   and the sub total as it's typed. Batch rows on the complete and receive pages. */
(function () {
  "use strict";
  var form = document.querySelector("[data-order-form]");
  if (!form) return;
  var body = form.querySelector("[data-lines]"), subtotal = form.querySelector("[data-subtotal]");
  var money = function (x) {
    return "$" + x.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  };
  function sum() {
    var total = 0;
    body.querySelectorAll("[data-line]").forEach(function (row) {
      var qty = parseFloat(row.querySelector("[name=qty]").value) || 0;
      var price = parseFloat(row.querySelector("[name=price]").value) || 0;
      var line = Math.round(qty * price * 100) / 100;
      row.querySelector("[data-line-total]").textContent = qty && price ? money(line) : "";
      total += line;
    });
    subtotal.textContent = money(total);
  }
  // A product is typed: its code, or picked from the list of codes and names as it's typed.
  var data = document.getElementById("order-product-data");
  var products = data ? JSON.parse(data.textContent) : [];
  var byCode = {}, byName = {};
  products.forEach(function (p) {
    byCode[(p.code || "").toLowerCase()] = p;
    byName[(p.name || "").toLowerCase()] = p;
    byName[((p.code || "") + " · " + (p.name || "")).toLowerCase()] = p;
  });
  function pick(input) {
    var row = input.closest("[data-line]"), typed = input.value.trim().toLowerCase();
    var p = byCode[typed] || byName[typed];
    var label = row.querySelector("[data-product-name]");
    if (!p) {
      label.textContent = typed ? "Not a product: pick one from the list" : "";
      label.classList.toggle("due-late", !!typed);
      return;
    }
    input.value = p.code;
    label.classList.remove("due-late");
    // A purchase order line: the units the product can be bought in, Unleashed's one chosen.
    var select = row.querySelector("[name=unit]");
    if (select && p.units) {
      // The same product again (the page drawn with it): its unit stays as chosen.
      var was = select.value.toLowerCase(), kept = null;
      select.innerHTML = "";
      p.units.forEach(function (u) {
        var o = document.createElement("option");
        o.value = o.textContent = u.name;
        select.appendChild(o);
        if (select.dataset.code === p.code && (u.name || "").toLowerCase() === was) kept = u.name;
      });
      select.value = kept || p.unit;
      select.dataset.code = p.code;
    }
    describe(row, p);
    var price = row.querySelector("[name=price]"), qty = row.querySelector("[name=qty]");
    var unit = unitOf(row, p), cost = unit ? unit.price : p.price;
    if (!price.value) setPrice(price, cost);
    if (!qty.value) qty.focus();
  }
  // The unit a purchase order line is in ({name, price, per, stock}), or null.
  function unitOf(row, p) {
    var select = row.querySelector("[name=unit]");
    if (!select || !p || !p.units) return null;
    var name = select.value.toLowerCase();
    return p.units.filter(function (u) { return (u.name || "").toLowerCase() === name; })[0] || null;
  }
  function setPrice(price, value) {
    if (value === null || value === undefined || value === "") { price.value = ""; price.dataset.auto = ""; return; }
    var v = +value;
    price.value = Math.abs(v * 100 - Math.round(v * 100)) < 1e-9 ? v.toFixed(2) : String(v);
    price.dataset.auto = price.value;  // filled in, not typed: changing the unit may change it
  }
  // A purchase order line: the price last paid for it in this unit, flagged when this one differs.
  function priceHint(row, p) {
    var hint = row.querySelector("[data-price-hint]");
    if (!hint) return;
    var unit = unitOf(row, p), last = unit && unit.last, price = parseFloat(row.querySelector("[name=price]").value);
    if (!last || isNaN(price)) { hint.hidden = true; return; }
    var change = last.price ? (price - last.price) / last.price : 0;
    hint.hidden = false;
    hint.classList.toggle("due-late", Math.abs(change) >= 0.02);
    hint.textContent = "Last paid " + money(last.price) + " per " + unit.name + (last.date ? " on " + last.date : "") +
      " (" + last.number + (last.supplier ? ", " + last.supplier : "") + ")" +
      (Math.abs(change) >= 0.005 ? ": this is " + (change > 0 ? "+" : "") + (change * 100).toFixed(1) + "%" : "");
  }
  // The product's name, and for a unit other than its stock unit, what's in one when known.
  function describe(row, p) {
    priceHint(row, p);
    var label = row.querySelector("[data-product-name]"), unit = unitOf(row, p);
    var stock = p.units ? p.units.filter(function (u) { return u.stock; })[0] : null;
    if (unit && !unit.stock) {
      label.textContent = p.name + ": ordered by the " + unit.name +
        (unit.per && stock ? " (" + unit.per + " " + stock.name + " in one)" : "") + ", priced per " + unit.name;
    } else {
      label.textContent = p.name + (unit ? " (" + unit.name + ")" : (p.unit ? " (" + p.unit + ")" : ""));
    }
  }
  body.addEventListener("change", function (e) {
    if (e.target.matches(".line-product")) { pick(e.target); sum(); }
    if (e.target.matches("[name=unit]")) {
      var row = e.target.closest("[data-line]");
      var p = byCode[(row.querySelector(".line-product").value || "").trim().toLowerCase()];
      if (!p) return;
      describe(row, p);
      // The price follows the unit unless one was typed.
      var price = row.querySelector("[name=price]"), unit = unitOf(row, p);
      if (unit && (!price.value || price.value === price.dataset.auto)) setPrice(price, unit.price);
      sum();
    }
  });
  body.addEventListener("input", function (e) {
    // Picking from the list fills the whole code at once: take it straight away.
    if (e.target.matches(".line-product") && byCode[e.target.value.trim().toLowerCase()] &&
        e.inputType !== "insertText" && e.inputType !== "deleteContentBackward") pick(e.target);
  });
  var charges = form.querySelector("[data-charges]"), addCharge = form.querySelector("[data-add-charge]");
  if (charges && addCharge) {
    addCharge.addEventListener("click", function () {
      var row = fromTemplate("order-charge-template", {});
      charges.appendChild(row);
      row.querySelector("select").focus();
    });
    charges.addEventListener("click", function (e) {
      var remove = e.target.closest("[data-remove-charge]");
      if (!remove) return;
      var row = remove.closest("[data-charge]");
      if (charges.querySelectorAll("[data-charge]").length > 1) { row.remove(); return; }
      row.querySelectorAll("input, select").forEach(function (el) { el.value = ""; });  // the last one: emptied
    });
  }
  body.addEventListener("input", sum);
  body.addEventListener("input", function (e) {
    if (!e.target.matches("[name=price]")) return;
    var row = e.target.closest("[data-line]");
    var p = byCode[(row.querySelector(".line-product").value || "").trim().toLowerCase()];
    if (p) priceHint(row, p);
  });
  // Lines drawn with the page (an order being edited, or drafted from what to order) show theirs too.
  body.querySelectorAll("[data-line]").forEach(function (row) {
    var p = byCode[(row.querySelector(".line-product").value || "").trim().toLowerCase()];
    if (p) priceHint(row, p);
  });
  body.addEventListener("click", function (e) {
    var remove = e.target.closest("[data-remove-line]");
    if (!remove) return;
    var row = remove.closest("[data-line]");
    if (body.querySelectorAll("[data-line]").length > 1) {
      row.remove();
    } else {
      row.querySelectorAll("input:not([type=hidden]), select").forEach(function (el) { el.value = ""; });
      row.querySelector("[name=line_guid]").value = "";
      row.querySelector("[data-product-name]").textContent = "";
      var unitSelect = row.querySelector("[name=unit]");
      if (unitSelect) { unitSelect.innerHTML = '<option value="">—</option>'; unitSelect.dataset.code = ""; }
    }
    sum();
  });
  form.querySelector("[data-add-line]").addEventListener("click", function () {
    var row = fromTemplate("order-line-template", {});
    body.appendChild(row);
    row.querySelector(".line-product").focus();
  });
  sum();
})();

(function () {
  "use strict";
  // Receiving: a batch number that's already in Unleashed adds to that batch (its expiry filled
  // in); any other is a new batch. New batch number makes one: the product code and today's
  // date (VSC-HG-261208), with -2, -3 on if that's taken.
  var data = document.getElementById("receive-batch-data");
  var info = data ? JSON.parse(data.textContent) : { known: {}, today: "" };
  function existing(code, number) {
    return (info.known[code] || []).filter(function (b) { return b.number === number; })[0];
  }
  function hint(box, row) {
    var input = row.querySelector("[data-receive-batch]"), note = row.querySelector("[data-batch-hint]");
    if (!input || !note) return;
    var number = input.value.trim(), there = number ? existing(box.dataset.product, number) : null;
    if (!number) { note.textContent = ""; return; }
    if (there) {
      note.textContent = "Adds to batch " + number + " (" + there.qty + " in stock).";
      var expiry = row.querySelector('input[type="date"]');
      if (expiry && !expiry.value && there.expiry) expiry.value = there.expiry;
    } else {
      note.textContent = "New batch: made in Unleashed when it's received.";
    }
  }
  function fresh(box, row) {
    var code = box.dataset.product || "BATCH", base = (code + "-" + info.today).slice(0, 46), taken = {};
    var mine = row.querySelector("[data-receive-batch]");
    (info.known[code] || []).forEach(function (b) { taken[b.number] = true; });
    box.querySelectorAll("[data-receive-batch]").forEach(function (i) { if (i !== mine) taken[i.value.trim()] = true; });
    var name = base, n = 1;
    while (taken[name]) name = base + "-" + (++n);
    return name;
  }
  document.querySelectorAll("[data-order-batches]").forEach(function (box) {
    var add = box.querySelector("[data-add-order-batch]"), template = box.querySelector("[data-order-batch-template]");
    if (!add || !template) return;
    add.addEventListener("click", function () {
      var holder = document.createElement("template");
      holder.innerHTML = template.innerHTML.trim();
      var row = holder.content.firstElementChild;
      add.before(row);
      row.querySelector("input").focus();
    });
    box.addEventListener("input", function (e) {
      if (e.target.matches("[data-receive-batch]")) hint(box, e.target.closest("[data-order-batch]"));
    });
    box.addEventListener("click", function (e) {
      if (!e.target.closest("[data-new-batch]")) return;
      var row = e.target.closest("[data-order-batch]");
      row.querySelector("[data-receive-batch]").value = fresh(box, row);
      hint(box, row);
    });
    box.querySelectorAll("[data-order-batch]").forEach(function (row) { hint(box, row); });
  });
})();

/* Stock adjustment and transfer forms: a product typed (code or name, picked from the list
   as it's typed), what the chosen warehouse holds of it, lines added and removed, and on an
   adjustment the change and the new quantity kept in step (enter either). */
(function () {
  "use strict";
  var form = document.querySelector("[data-stock-form]");
  if (!form) return;
  var adjust = form.dataset.kind === "adjust";
  var body = form.querySelector("[data-lines]"), warehouse = form.querySelector("[data-stock-warehouse]");
  var read = function (id) { var el = document.getElementById(id); return el ? JSON.parse(el.textContent) : null; };
  var products = read("stock-product-data") || [], levels = read("stock-levels") || {};
  var byCode = {}, byName = {};
  products.forEach(function (p) {
    byCode[p.code.toLowerCase()] = p;
    byName[(p.name || "").toLowerCase()] = p;
    byName[(p.code + " · " + (p.name || "")).toLowerCase()] = p;
  });
  var fmt = function (x) { return (Math.round(x * 10000) / 10000).toLocaleString(); };
  function have(code) {
    var at = levels[warehouse.value] || {};
    return at[code] || [0, 0];
  }
  function show(row) {
    var input = row.querySelector(".line-product"), typed = input.value.trim().toLowerCase();
    var p = byCode[typed] || byName[typed], label = row.querySelector("[data-product-name]"), cell = row.querySelector("[data-have]");
    if (!p) {
      label.textContent = typed ? "Not a product that holds stock: pick one from the list" : "";
      label.classList.toggle("due-late", !!typed);
      cell.textContent = "";
      return null;
    }
    if (input.value !== p.code) input.value = p.code;
    label.textContent = p.name + (p.unit ? " (" + p.unit + ")" : "") + (p.batch ? " · by batch" : "");
    label.classList.remove("due-late");
    var h = have(p.code);
    cell.textContent = fmt(h[0]);
    if (adjust) {
      var cost = row.querySelector("[name=unit_cost]");
      var avg = h[0] > 0 ? h[1] / h[0] : (p.cost || 0);
      cost.placeholder = avg ? avg.toFixed(2) : "";
    }
    return h;
  }
  function sync(row, from) {
    var h = show(row);
    if (!adjust || !h) return;
    var change = row.querySelector("[name=change]"), next = row.querySelector("[name=new_qty]");
    if (from === "change" && change.value !== "") next.value = String(Math.round((h[0] + parseFloat(change.value)) * 10000) / 10000);
    if (from === "new_qty" && next.value !== "") change.value = String(Math.round((parseFloat(next.value) - h[0]) * 10000) / 10000);
    if (from === "change" && change.value === "") next.value = "";
    if (from === "new_qty" && next.value === "") change.value = "";
  }
  body.addEventListener("change", function (e) {
    if (e.target.matches(".line-product")) sync(e.target.closest("[data-line]"), "product");
  });
  body.addEventListener("input", function (e) {
    var row = e.target.closest("[data-line]");
    if (e.target.matches(".line-product") && byCode[e.target.value.trim().toLowerCase()] &&
        e.inputType !== "insertText" && e.inputType !== "deleteContentBackward") show(row);
    if (e.target.name === "change" || e.target.name === "new_qty") sync(row, e.target.name);
  });
  body.addEventListener("click", function (e) {
    var remove = e.target.closest("[data-remove-line]");
    if (!remove) return;
    var row = remove.closest("[data-line]");
    if (body.querySelectorAll("[data-line]").length > 1) { row.remove(); return; }
    row.querySelectorAll("input").forEach(function (el) { el.value = ""; });
    show(row);
  });
  form.querySelector("[data-add-line]").addEventListener("click", function () {
    var row = fromTemplate("stock-line-template", {});
    body.appendChild(row);
    row.querySelector(".line-product").focus();
  });
  warehouse.addEventListener("change", function () {
    body.querySelectorAll("[data-line]").forEach(function (row) { sync(row, "new_qty"); });
  });
  body.querySelectorAll("[data-line]").forEach(function (row) {
    if (row.querySelector(".line-product").value) sync(row, row.querySelector("[name=new_qty]") && row.querySelector("[name=new_qty]").value ? "new_qty" : "change");
  });
})();

/* A long list of equipment (or anything else ticked from a list) narrowed by typing. */
(function () {
  "use strict";
  document.querySelectorAll("[data-filter-list]").forEach(function (input) {
    var list = document.getElementById(input.dataset.filterList);
    if (!list) return;
    input.addEventListener("input", function () {
      var q = input.value.trim().toLowerCase();
      list.querySelectorAll("label").forEach(function (label) {
        label.hidden = !!q && label.textContent.toLowerCase().indexOf(q) < 0;
      });
    });
  });
  // "Tick every task" on the Tasks list.
  document.querySelectorAll("[data-select-all]").forEach(function (all) {
    all.addEventListener("change", function () {
      document.querySelectorAll('input[name="task"]').forEach(function (box) { box.checked = all.checked; });
    });
  });
})();

// A store's request: typing what's on hand fills in what to ask for (par - on hand, rounded up),
// until "Ask for" is typed in by hand.
(function () {
  "use strict";
  var sheet = document.querySelector("[data-par-sheet]");
  if (!sheet) return;
  sheet.addEventListener("input", function (e) {
    var row = e.target.closest("tr[data-par]");
    if (!row) return;
    var ask = row.querySelector("[data-ask]");
    if (e.target === ask) { ask.dataset.typed = ask.value === "" ? "" : "1"; return; }
    if (!e.target.matches("[data-on-hand]") || ask.dataset.typed) return;
    var onHand = e.target.value === "" ? null : parseFloat(e.target.value);
    if (onHand === null || isNaN(onHand)) { ask.value = ""; return; }
    var need = Math.ceil(Math.max(parseFloat(row.dataset.par) - onHand, 0) - 1e-9);
    ask.value = need > 0 ? String(need) : "0";
  });
})();

// A store's par levels: product names shown as they're typed, and rows added.
(function () {
  "use strict";
  var rows = document.querySelector("[data-par-rows]");
  if (!rows) return;
  var names = JSON.parse(document.getElementById("store-product-names").textContent);
  var lower = {};
  Object.keys(names).forEach(function (c) { lower[c.toLowerCase()] = c; });
  rows.addEventListener("change", function (e) {
    if (!e.target.matches(".line-product")) return;
    var code = lower[e.target.value.trim().toLowerCase()], label = e.target.parentNode.querySelector("[data-par-name]");
    if (code) e.target.value = code;
    label.textContent = code ? names[code] : (e.target.value.trim() ? "Not a product: pick one from the list" : "");
    label.classList.toggle("due-late", !code && !!e.target.value.trim());
  });
  document.querySelector("[data-add-par]").addEventListener("click", function () {
    var row = fromTemplate("par-row-template", {});
    rows.appendChild(row);
    row.querySelector("input").focus();
  });
})();

// The waste log: another product's line, without saving.
(function () {
  "use strict";
  var add = document.querySelector("[data-add-waste]");
  if (!add) return;
  var lines = document.querySelector("[data-waste-lines]");
  add.addEventListener("click", function () {
    if (lines.querySelectorAll(".waste-line").length >= 40) return;
    var line = fromTemplate("waste-line-template", {});
    lines.appendChild(line);
    line.querySelector("input").focus();
  });
})();

// A vendor's delivery schedule: another order day, without saving.
(function () {
  "use strict";
  var add = document.querySelector("[data-add-rule]");
  if (!add) return;
  var rules = document.querySelector("[data-rules]");
  add.addEventListener("click", function () {
    var rows = rules.querySelectorAll("tr");
    if (rows.length >= 14) return;
    var row = rows[rows.length - 1].cloneNode(true);
    row.querySelectorAll("select").forEach(function (s) { s.selectedIndex = 0; });
    rules.appendChild(row);
    row.querySelector("select").focus();
  });
})();

/* A sales order's lines: a product tracked by batch shows its batches under it as soon as it's
   picked, the first expiring of what's in stock where the order ships from filled in for the
   quantity; they can be changed, split across batches, or added to. What's chosen goes in the
   line's hidden "batches" field ([[number, quantity], ...]) and is saved with the order. A
   warehouse transfer's lines work the same way, from the warehouse it comes from. */
(function () {
  "use strict";
  var made = 0;
  function picker(form, stock, products, warehouse, where) {
  var tracked = {}, byCode = {};
  products.forEach(function (p) {
    byCode[(p.code || "").toLowerCase()] = p;
    if (p.batch) tracked[p.code] = true;
  });
  var body = form.querySelector("[data-lines]");
  function num(v) { var x = parseFloat(v); return isNaN(x) ? 0 : x; }
  function plain(x) { return String(Math.round(x * 10000) / 10000); }
  function codeOf(row) {
    var p = byCode[(row.querySelector(".line-product").value || "").trim().toLowerCase()];
    return p ? p.code : "";
  }
  function here(code) {
    var where = warehouse ? warehouse.value : "";
    return (stock[code] || []).filter(function (b) { return !where || !b.warehouse || b.warehouse === where; });
  }
  function dateText(iso) {
    if (!iso) return "";
    var d = new Date(iso + "T00:00:00");
    return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  }
  function firstExpiring(code, qty) {
    var need = qty, out = [];
    here(code).forEach(function (b) {
      if (need <= 1e-9) return;
      var take = Math.min(need, b.qty);
      out.push([b.number, take]);
      need -= take;
    });
    return out;
  }
  function read(box) {
    var rows = [];
    box.querySelectorAll("[data-batch-row]").forEach(function (r) {
      var n = r.querySelector("[data-batch-number]").value.trim(), q = num(r.querySelector("[data-batch-qty]").value);
      if (n || q) rows.push([n, q]);
    });
    return rows;
  }
  function save(row) {
    var box = row.querySelector("[data-line-batches]"), field = row.querySelector("[data-batches-value]");
    var rows = box.hidden ? [] : read(box).filter(function (r) { return r[0] && r[1] > 0; });
    field.value = rows.length ? JSON.stringify(rows) : "";
    status(row);
  }
  function status(row) {
    var box = row.querySelector("[data-line-batches]"), note = box.querySelector("[data-batch-note]");
    if (!note) return;
    var qty = num(row.querySelector("[name=qty]").value), code = codeOf(row);
    var given = read(box).reduce(function (t, r) { return t + (r[0] ? r[1] : 0); }, 0);
    var have = here(code).reduce(function (t, b) { return t + b.qty; }, 0);
    note.classList.remove("due-late");
    if (!qty) {
      note.textContent = "Enter the quantity, and its batches are filled in.";
    } else if (!have) {
      note.textContent = "No batches of this in stock " + where + ", so it can't go out. Receive or move some in first.";
      note.classList.add("due-late");
    } else if (over(box, code)) {
      note.textContent = over(box, code);
      note.classList.add("due-late");
    } else if (Math.abs(given - qty) > 1e-6) {
      note.textContent = "The batches add up to " + plain(given) + " of the " + plain(qty) + " on the line." +
        (given < qty && have < qty ? " Only " + plain(have) + " in stock here." : "");
      note.classList.add("due-late");
    } else if (over(box, code)) {
      note.textContent = over(box, code);
      note.classList.add("due-late");
    } else {
      note.textContent = "✓ The batches cover all " + plain(qty) + ".";
    }
  }
  // A batch that isn't in stock where it goes out from, or asked for more of than it has (it
  // can't be saved: Core checks again with Unleashed).
  function over(box, code) {
    var left = {};
    here(code).forEach(function (b) { left[b.number] = (left[b.number] || 0) + b.qty; });
    var asked = {};
    read(box).forEach(function (r) { if (r[0]) asked[r[0]] = (asked[r[0]] || 0) + r[1]; });
    var missing = Object.keys(asked).filter(function (n) { return !(n in left); })[0];
    if (missing) return "Batch " + missing + " isn't in stock " + where + ": pick one from the list.";
    var name = Object.keys(asked).filter(function (n) { return asked[n] > left[n] + 1e-6; })[0];
    return name ? "Batch " + name + " has only " + plain(left[name]) + " in stock here." : "";
  }
  function batchRow(box, code, number, qty) {
    var list = box.querySelector("datalist");
    var r = document.createElement("div");
    r.className = "batch-pick";
    r.setAttribute("data-batch-row", "");
    r.innerHTML = '<input class="text-input" data-batch-number maxlength="50" placeholder="Batch" aria-label="Batch">' +
      '<input class="qty-input" type="number" data-batch-qty min="0" step="any" inputmode="decimal" aria-label="How many from this batch">' +
      '<button type="button" class="btn btn-quiet" data-remove-batch aria-label="Remove this batch">✕</button>';
    var n = r.querySelector("[data-batch-number]");
    n.setAttribute("list", list.id);
    n.value = number || "";
    r.querySelector("[data-batch-qty]").value = qty ? plain(qty) : "";
    box.querySelector("[data-batch-rows]").appendChild(r);
    return r;
  }
  function draw(row, rows) {
    var box = row.querySelector("[data-line-batches]"), code = codeOf(row);
    box.innerHTML = '<div class="batch-head">Batches</div><div data-batch-rows></div>' +
      '<datalist id="batch-list-' + (++made) + '"></datalist>' +
      '<div class="batch-actions"><button type="button" class="btn btn-quiet" data-add-batch>+ Another batch</button>' +
      '<span class="small" data-batch-note></span></div>';
    var list = box.querySelector("datalist");
    here(code).forEach(function (b) {
      var o = document.createElement("option");
      o.value = b.number;
      o.textContent = plain(b.qty) + " left" + (b.expiry ? ", expires " + dateText(b.expiry) : "");
      list.appendChild(o);
    });
    (rows.length ? rows : [["", num(row.querySelector("[name=qty]").value)]]).forEach(function (r) {
      batchRow(box, code, r[0], r[1]);
    });
    save(row);
  }
  // A line: shown only for a product tracked by batch. Filled in by itself (first expiring) until
  // someone changes a batch; after that it's theirs, and only the note says if it doesn't add up.
  function refresh(row, why) {
    var box = row.querySelector("[data-line-batches]"), code = codeOf(row);
    if (!code || !tracked[code]) {
      box.hidden = true;
      box.innerHTML = "";
      save(row);
      return;
    }
    var mine = box.dataset.mine === "1";
    if (why === "product" && box.dataset.code !== code) mine = false;  // another product: start again
    box.hidden = false;
    box.dataset.code = code;
    box.dataset.mine = mine ? "1" : "0";
    if (mine && box.querySelector("[data-batch-rows]")) {
      if (why === "warehouse") draw(row, read(box)); else status(row);
      return;
    }
    draw(row, firstExpiring(code, num(row.querySelector("[name=qty]").value)));
  }
  body.addEventListener("change", function (e) {
    var row = e.target.closest("[data-line]");
    if (!row) return;
    if (e.target.matches(".line-product")) refresh(row, "product");
  });
  body.addEventListener("input", function (e) {
    var row = e.target.closest("[data-line]");
    if (!row) return;
    if (e.target.matches("[name=qty]")) refresh(row, "qty");
    else if (e.target.matches(".line-product") && byCode[e.target.value.trim().toLowerCase()]) refresh(row, "product");
    else if (e.target.closest("[data-batch-row]")) {
      row.querySelector("[data-line-batches]").dataset.mine = "1";
      save(row);
    }
  });
  body.addEventListener("click", function (e) {
    var row = e.target.closest("[data-line]");
    if (!row) return;
    var box = row.querySelector("[data-line-batches]");
    if (e.target.closest("[data-add-batch]")) {
      box.dataset.mine = "1";
      batchRow(box, codeOf(row), "", "").querySelector("[data-batch-number]").focus();
      save(row);
    } else if (e.target.closest("[data-remove-batch]")) {
      box.dataset.mine = "1";
      var rows = box.querySelectorAll("[data-batch-row]");
      var r = e.target.closest("[data-batch-row]");
      if (rows.length > 1) r.remove(); else r.querySelectorAll("input").forEach(function (i) { i.value = ""; });
      save(row);
    }
  });
  if (warehouse) warehouse.addEventListener("change", function () {
    body.querySelectorAll("[data-line]").forEach(function (row) { refresh(row, "warehouse"); });
  });
  // Lines drawn with the page: an order being changed keeps the batches it has.
  body.querySelectorAll("[data-line]").forEach(function (row) {
    var code = codeOf(row), box = row.querySelector("[data-line-batches]");
    if (!code || !tracked[code]) return;
    var kept = [];
    try { kept = JSON.parse(row.querySelector("[data-batches-value]").value || "[]"); } catch (err) { kept = []; }
    box.hidden = false;
    box.dataset.code = code;
    box.dataset.mine = kept.length ? "1" : "0";
    draw(row, kept.length ? kept : firstExpiring(code, num(row.querySelector("[name=qty]").value)));
  });
  }
  var json = function (el) { try { return el ? JSON.parse(el.textContent) : null; } catch (e) { return null; } };
  var sales = document.querySelector("[data-order-form]");
  var salesStock = json(document.getElementById("order-batch-data")), salesProducts = json(document.getElementById("order-product-data"));
  if (sales && salesStock && salesProducts) picker(sales, salesStock, salesProducts, sales.querySelector("[name=warehouse]"), "where it ships from");
  var transfer = document.querySelector("[data-batch-form]");
  if (transfer) {
    var transferStock = json(transfer.querySelector("[data-batch-stock]")), transferProducts = json(document.getElementById("stock-product-data"));
    if (transferStock && transferProducts) picker(transfer, transferStock, transferProducts, transfer.querySelector("[name=source]"),
                                                  "in the warehouse it comes from");
  }
})();

/* A product's form: another unit row, and a new product's code suggested from its group (the
   next number after the group's highest, when its codes are numbers). */
(function () {
  "use strict";
  var form = document.querySelector("[data-product-form]");
  if (!form) return;
  var add = form.querySelector("[data-add-alt-unit]"), rows = form.querySelector("[data-alt-units]");
  if (add && rows) add.addEventListener("click", function () {
    var last = rows.querySelector("tr:last-child");
    if (!last || rows.children.length >= 6) return;
    var row = last.cloneNode(true);
    row.querySelector("select").value = "";
    row.querySelector("input").value = "";
    rows.appendChild(row);
    row.querySelector("select").focus();
  });
  var data = document.getElementById("next-codes"), group = form.querySelector("[data-group]");
  var code = form.querySelector("[data-code]"), note = form.querySelector("[data-next-code]");
  if (!data || !group || !code || !note) return;
  var next = JSON.parse(data.textContent), suggested = "";
  function suggest() {
    var value = next[group.value] || "";
    if (!code.value || code.value === suggested) code.value = value;  // never over one typed
    suggested = value;
    note.textContent = value ? "Next code in " + group.value + ": " + value : "";
  }
  group.addEventListener("change", suggest);
  code.addEventListener("input", function () { if (code.value !== suggested) suggested = ""; });
  if (!code.value) suggest();
})();

/* WMS scan screens: a Zebra scanner types the barcode and presses Enter. Enter in a field moves
   to the next empty one, and sends the form only when they're all filled, so a scan never sends
   it half done. */
(function () {
  "use strict";
  document.querySelectorAll("[data-scan-form]").forEach(function (form) {
    form.addEventListener("keydown", function (e) {
      if (e.key !== "Enter" || !e.target.matches("input")) return;
      var fields = Array.prototype.slice.call(form.querySelectorAll("input[data-scan], input[required]"))
        .filter(function (i) { return i.type !== "hidden" && i.type !== "radio" && !i.disabled; });
      var empty = fields.filter(function (i) { return !i.value.trim(); });
      if (!e.target.value.trim()) { e.preventDefault(); return; }
      var next = empty.filter(function (i) { return i !== e.target; })[0];
      if (next) {
        e.preventDefault();
        next.focus();
        if (next.select) next.select();
      }
    });
  });
})();
