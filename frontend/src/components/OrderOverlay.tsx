// OrderOverlay.tsx — the two moments an Edition O buyer comes back to the app:
//
//   #order=<id>        Stripe's success redirect. Confirms the payment landed
//                      and says what happens next (the reading is written and
//                      reviewed by hand, then emailed).
//   #download=<token>  The link in the delivery email. The token is a bearer
//                      for one PDF, so it is read from the FRAGMENT (never sent
//                      to any server in a URL), scrubbed from the address bar
//                      at module load, and POSTed to /api/orders/download.
import React, { useEffect, useState } from "react";
import { downloadOrder, orderStatus, ApiError } from "../api/client";

const CAPTURED: { order: string | null; download: string | null } = (() => {
  try {
    const frag = new URLSearchParams(window.location.hash.replace(/^#/, ""));
    const order = frag.get("order");
    const download = frag.get("download");
    if (order === null && download === null) return { order: null, download: null };
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
    return { order, download };
  } catch {
    return { order: null, download: null };
  }
})();

const PRODUCT_NAME: Record<string, string> = {
  celtic_cross: "The Celtic Cross",
  natal_tarot: "Natal Chart & Tarot",
  grimoire: "The Grimoire & Deck",
};

export const OrderOverlay: React.FC = () => {
  const [open, setOpen] = useState(CAPTURED.order !== null || CAPTURED.download !== null);
  const [status, setStatus] = useState<{ sku: string; status: string } | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // The webhook usually lands before the browser returns, but not always:
  // poll briefly, then fall back to a calm "it will arrive" message.
  useEffect(() => {
    const id = CAPTURED.order;
    if (!id) return;
    let tries = 0;
    let stop = false;
    const tick = async () => {
      try {
        const s = await orderStatus(id);
        if (stop) return;
        setStatus(s);
        if (s.status === "pending" && ++tries < 10) setTimeout(tick, 2000);
      } catch {
        if (!stop) setNote("We couldn't look up that order just now — if you paid, your receipt from Stripe is your proof, and the reading is on its way.");
      }
    };
    void tick();
    return () => { stop = true; };
  }, []);

  const download = async () => {
    if (!CAPTURED.download) return;
    setBusy(true);
    setNote(null);
    try {
      const blob = await downloadOrder(CAPTURED.download);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "Astra Arcana reading.pdf";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60_000);
      setNote("Your reading is downloading. Keep this email — the link works until it expires.");
    } catch (e) {
      setNote(
        e instanceof ApiError && e.status === 404
          ? "This link has expired or isn't valid any more. Reply to your delivery email and we'll send a fresh one."
          : (e as Error).message || "The download didn't start — try again.",
      );
    } finally {
      setBusy(false);
    }
  };

  if (!open) return null;
  const close = () => setOpen(false);

  return (
    <div className="modal-overlay" onClick={close}>
      <div className="modal order-modal" onClick={(e) => e.stopPropagation()}>
        <button className="modal-close" onClick={close} aria-label="Close">×</button>
        {CAPTURED.download ? (
          <>
            <h2 className="section" style={{ marginTop: 0 }}>✦ Your reading is ready</h2>
            <p>Written for you by Astra and reviewed by hand.</p>
            <button className={`pricing-buy ${busy ? "is-live" : ""}`} disabled={busy} onClick={download}>
              {busy ? "Preparing…" : "Download your PDF"}
            </button>
          </>
        ) : (
          <>
            <h2 className="section" style={{ marginTop: 0 }}>✦ Thank you</h2>
            {status && status.status !== "pending" ? (
              <p>
                Payment received for <b>{PRODUCT_NAME[status.sku] ?? "your reading"}</b>.
                Astra is writing it now; once it has been reviewed by hand it will arrive
                at the email you gave Stripe, as a download link, within seven days.
                {status.sku === "grimoire" && " Your deck is printed to order and ships after."}
              </p>
            ) : status ? (
              <p>Confirming your payment with Stripe…</p>
            ) : (
              <p>Looking up your order…</p>
            )}
            <p className="pricing-fine">
              Nothing Astra produces is a life sentence — it is a life poem.
            </p>
          </>
        )}
        {note && <p className="pricing-fine">{note}</p>}
      </div>
    </div>
  );
};
