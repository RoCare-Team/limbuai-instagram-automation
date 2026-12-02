import { useCallback, useEffect, useState } from "react";
import { api } from "../api.js";
import { useToast } from "../components/Toasts.jsx";
import { fmtDateTime } from "../utils.js";

export default function Messages({ username, onSent }) {
  const toast = useToast();
  const [list, setList] = useState({ loading: true, items: [], error: null, status: 0 });
  const [openId, setOpenId] = useState(null);
  const [thread, setThread] = useState({ loading: false, items: [], error: null });
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);

  const loadList = useCallback(async () => {
    setList((l) => ({ ...l, loading: true }));
    try {
      const res = await api.dms();
      setList({ loading: false, items: res.data || [], error: null, status: 200 });
    } catch (e) {
      setList({ loading: false, items: [], error: e.message, status: e.status });
    }
  }, []);

  useEffect(() => {
    loadList();
  }, [loadList]);

  useEffect(() => {
    if (!openId) return;
    let stale = false;
    setText("");
    setThread({ loading: true, items: [], error: null });
    api.dmMessages(openId).then(
      (res) => !stale && setThread({ loading: false, items: [...(res.messages?.data || [])].reverse(), error: null }),
      (e) => !stale && setThread({ loading: false, items: [], error: e.message })
    );
    return () => {
      stale = true;
    };
  }, [openId]);

  const other = (c) => (c?.participants?.data || []).find((p) => p.username !== username);
  const person = other(list.items.find((c) => c.id === openId));

  async function sendMessage(e) {
    e.preventDefault();
    const message = text.trim();
    if (!message || !person) return;
    setSending(true);
    try {
      const res = await api.sendDm(person.id, message);
      setThread((t) => ({
        ...t,
        items: [...t.items, { id: res.message_id || String(Date.now()), from: { username }, message, created_time: new Date().toISOString() }],
      }));
      setText("");
      toast("Message sent");
      onSent();
    } catch (err) {
      toast(err.message, "err");
    }
    setSending(false);
  }

  if (list.status === 403)
    return (
      <div className="card empty">
        <p>{list.error}</p>
        <a className="btn ig" href="/auth/login">
          Continue with Instagram
        </a>
      </div>
    );

  return (
    <div className="inbox">
      <div className="card">
        <div className="row pad">
          <div className="h2">Conversations</div>
          <span className="spacer" />
          <button className="btn sm" onClick={loadList} disabled={list.loading}>
            Refresh
          </button>
        </div>
        {list.error && <div className="empty">{list.error}</div>}
        {list.loading && !list.items.length && <div className="empty">Loading…</div>}
        {!list.loading && !list.error && !list.items.length && <div className="empty">No conversations yet</div>}
        {list.items.map((c) => (
          <button key={c.id} className={`conv ${c.id === openId ? "active" : ""}`} onClick={() => setOpenId(c.id)} disabled={sending}>
            <b>@{other(c)?.username || "Instagram user"}</b>
            <span className="sub">{fmtDateTime(c.updated_time)}</span>
          </button>
        ))}
      </div>

      <div className="card pad">
        {!openId && <div className="empty">Choose a conversation to read and reply.</div>}
        {openId && (
          <>
            <div className="h2">@{person?.username || "Instagram user"}</div>
            <div className="thread">
              {thread.loading && <div className="empty">Loading…</div>}
              {thread.error && <div className="empty">{thread.error}</div>}
              {thread.items.map((m) => (
                <div key={m.id} className={`bubble ${m.from?.username === username ? "own" : ""}`}>
                  {m.message || "(attachment)"}
                  <small>{fmtDateTime(m.created_time)}</small>
                </div>
              ))}
            </div>
            <form className="row" onSubmit={sendMessage}>
              <input
                className="input grow"
                aria-label="Your reply"
                placeholder="Write a reply…"
                maxLength={1000}
                value={text}
                onChange={(e) => setText(e.target.value)}
              />
              <button className="btn primary" disabled={sending || !text.trim() || !person}>
                {sending ? "Sending…" : "Send"}
              </button>
            </form>
            <p className="hint">You can reply within 24 hours of the person's last message.</p>
          </>
        )}
      </div>
    </div>
  );
}
