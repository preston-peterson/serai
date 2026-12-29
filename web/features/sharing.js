// Sharing (item 29): a session, or every session with one of your tags, with
// another user -- to watch (view) or to attach and type (use). Everything else
// about a session stays with its owner and admins; the server enforces that,
// this only offers what it will allow.
//
// Three surfaces:
//   - shareControl(): the people + levels list, used by Edit session's
//     "Shared with" row and by the Share a tag dialog
//   - openShareTag(): the workspace picker's "Share a tag…"
//   - sharingPanel(): Account → Sharing, everything you share in one table
// Sharing needs serai's own login: with SERAI_AUTH=off there is nobody to share
// with, so none of it is offered.

import { h, fill } from "../core/dom.js";
import { get, post } from "../core/api.js";
import * as store from "../core/state.js";
import * as dialog from "../core/dialog.js";
import * as topbar from "../views/topbar.js";
import { kindInfo } from "../term/pane.js";

const LEVELS = ["view", "use"];
let names = null;                          // a promise of the other usernames

export function mount() {
  topbar.addTagMenuItem(() => (sharingOn() && myTags().length
    ? { label: "Share a tag…", icon: "⇄", onClick: () => openShareTag() } : null));
}

export const sharingOn = () => {
  const a = store.get().auth;
  return !!(a && a.enabled && a.user);
};

const me = () => (store.get().auth || {}).user || "";

/** Everyone else on this serai, fetched once per page (a new account shows up
 *  after a reload, like everything else in the account list). */
export function usernames() {
  if (!names) names = get("/api/usernames").then((r) => r.users || []).catch(() => { names = null; return []; });
  return names;
}

/** Your own sessions' tags -- the only ones a tag share can cover. An admin sees
 *  everyone's sessions, but shares only the ones that are theirs. */
function myTags() {
  const tags = new Set();
  for (const s of store.get().sessions) if (s.owner === me()) for (const t of s.tags || []) tags.add(t);
  return [...tags].sort();
}

function levelSeg(level, onPick) {
  const el = h("div.seg");
  const draw = () => fill(el, ...LEVELS.map((l) => h(`button${l === level ? ".on" : ""}`, {
    type: "button", onclick: () => { level = l; draw(); onPick(l); },
  }, l)));
  draw();
  return el;
}

/** The people + levels list. initial: {user: level}. exclude: names that can't
 *  be added (the session's owner, when an admin edits someone else's). Returns
 *  {el, value()} -- value() is the {user: level} it now says. */
export function shareControl(initial = {}, { exclude = [] } = {}) {
  const st = { ...initial };
  const el = h("div.sharelist");
  let others = [];

  function draw() {
    const rows = Object.keys(st).sort().map((who) => h("div.sharerow",
      h("span.who", h("span.avatar", who[0].toUpperCase()), who),
      levelSeg(st[who], (l) => { st[who] = l; }),
      h("button.x", { type: "button", title: `Stop sharing with ${who}`,
        onclick: () => { delete st[who]; draw(); } }, "✕")));
    const addable = others.filter((u) => !(u in st) && !exclude.includes(u));
    const sel = h("select.select", {
      onchange: () => { if (sel.value) { st[sel.value] = "view"; draw(); } },
    }, h("option", { value: "" }, addable.length ? "add a person…" : "nobody else to add"),
      ...addable.map((u) => h("option", { value: u }, u)));
    sel.disabled = !addable.length;
    fill(el, ...rows, h("div.shareadd", sel));
  }

  draw();
  usernames().then((list) => { others = list; draw(); });
  return { el, value: () => ({ ...st }) };
}

/** Post every difference between two {user: level} maps through post(user, level). */
export async function applyShares(before, after, postOne) {
  for (const who of new Set([...Object.keys(before), ...Object.keys(after)])) {
    const want = after[who] || "";
    if ((before[who] || "") !== want) await postOne(who, want);
  }
}

// --------------------------------------------------------------- Share a tag

export async function openShareTag(preselect) {
  const tags = myTags();
  if (!tags.length) return void dialog.toast("None of your sessions has a tag yet.", "warn", 4000);
  let server;
  try {
    server = await tagShares();
  } catch (err) {
    return void dialog.toast(err.message, "error", 5000);
  }
  const cur0 = store.get().tag;
  let tag = tags.includes(preselect) ? preselect : tags.includes(cur0) ? cur0 : tags[0];
  const edits = {};                          // tag -> the control, once that tag was shown
  const help = h("div.help");
  const slot = h("div.sharelist-slot");
  const tagSeg = h("div.seg");

  function show(t) {
    tag = t;
    fill(tagSeg, ...tags.map((x) => h(`button${x === tag ? ".on" : ""}`, { type: "button", onclick: () => show(x) }, x)));
    fill(help, "every session of yours tagged ", h("b", { class: "mono" }, tag),
      ", now and later · untag one to stop sharing it");
    if (!edits[tag]) edits[tag] = shareControl(server[tag] || {});
    fill(slot, edits[tag].el);
  }
  show(tag);

  let busy = false;
  async function save() {
    if (busy) return false;
    busy = true;
    try {
      for (const [t, ctl] of Object.entries(edits)) {
        await applyShares(server[t] || {}, ctl.value(), (user, level) =>
          post("/api/share-tag", { tag: t, user, level }));
        server[t] = ctl.value();
      }
      dialog.toast("sharing saved");
      window.dispatchEvent(new CustomEvent("serai:poll"));
      return true;
    } catch (err) {
      dialog.toast(err.message, "error", 5000);
      return false;
    } finally {
      busy = false;
    }
  }

  return dialog.open({
    cls: "form",
    title: "Share a tag",
    body: [
      h("div.field", h("label", "Tag"), tagSeg, help),
      h("div.field", h("label", "Shared with"), slot),
    ],
    actions: [
      { label: "Cancel" },
      { label: "Save", kind: "primary", onClick: save },    // a false return keeps it open
    ],
  });
}

/** {tag: {user: level}} for what the caller shares by tag. */
async function tagShares() {
  const r = await get("/api/shares");
  const out = {};
  for (const { tag, user, level } of r.tags || []) (out[tag] = out[tag] || {})[user] = level;
  return out;
}

// --------------------------------------------------------- Account → Sharing

export function sharingPanel() {
  const box = h("div.p");

  async function redraw() {
    let r;
    try { r = await get("/api/shares"); } catch (err) { fill(box, h("div.help", err.message)); return; }
    const rows = [
      ...(r.sessions || []).map((x) => ({ ...x, what: "session" })),
      ...(r.tags || []).map((x) => ({ ...x, what: "tag" })),
    ];
    fill(box,
      h("div.dsec", "What you share"),
      rows.length
        ? h("table.table",
          h("thead", h("tr", h("th", "Shared"), h("th", "With"), h("th", "Can"), h("th", ""))),
          h("tbody", ...rows.map(shareRow)))
        : h("div.help", { style: { margin: "0" } },
          "Nothing yet. Share a session from its Edit form, or a tag from the workspace picker."),
      h("div.dsec", "Shared with you"),
      sharedWithMe());
  }

  function shareRow(x) {
    const send = (level) => (x.what === "session"
      ? post("/api/share", { host: x.host, name: x.name, user: x.user, level })
      : post("/api/share-tag", { tag: x.tag, user: x.user, level }));
    const what = x.what === "session"
      ? [h(`span.kind.${kindInfo(x.kind).chip}`, kindInfo(x.kind).chip.toUpperCase()), " ", x.label || x.name]
      : ["◇ ", x.tag, " ", h("span", { style: { color: "var(--text-faint)" } }, `· tag, ${tagCount(x.tag)}`)];
    return h("tr",
      h("td.n", ...what),
      h("td.n", x.user),
      h("td", levelSeg(x.level, async (l) => {
        try { await send(l); dialog.toast("sharing saved"); } catch (err) { dialog.toast(err.message, "error", 5000); redraw(); }
      })),
      h("td", h("button.btn.sm", { type: "button", onclick: async () => {
        try { await send(""); } catch (err) { dialog.toast(err.message, "error", 5000); }
        window.dispatchEvent(new CustomEvent("serai:poll"));
        redraw();
      } }, "Stop")));
  }

  redraw();
  return box;
}

function tagCount(tag) {
  const n = store.get().sessions.filter((s) => s.owner === me() && (s.tags || []).includes(tag)).length;
  return `${n} session${n === 1 ? "" : "s"}`;
}

function sharedWithMe() {
  const theirs = store.get().sessions.filter((s) => !store.isMine(s));
  if (!theirs.length) {
    return h("div.help", { style: { margin: "0" } }, "Nothing yet. Sessions other people share with you appear in your rail under ",
      h("b", { class: "mono" }, "shared · <name>"), ".");
  }
  return h("table.table",
    h("thead", h("tr", h("th", "Session"), h("th", "From"), h("th", "Can"))),
    h("tbody", ...theirs.map((s) => h("tr",
      h("td.n", h(`span.kind.${kindInfo(s.kind).chip}`, kindInfo(s.kind).chip.toUpperCase()), " ", s.label || s.name),
      h("td.n", s.owner),
      h("td", s.access)))));
}
