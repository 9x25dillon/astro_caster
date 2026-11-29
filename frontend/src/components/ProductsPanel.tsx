// ProductsPanel.tsx — Edition O's whole shop: three one-time PDF readings.
//
// The observatory is free and fully unlocked; nothing here gates a feature.
// What is sold is an object — a reading written for one person, reviewed by
// hand, delivered by email as a PDF (and, for the Grimoire, a printed deck).
//
// The order is drawn from the chart ON SCREEN, so the panel refuses to sell a
// reading of the current sky, the demo chart or the placeholder: a buyer who
// has not entered their own birth data is asked to, not charged for a
// stranger's sky. Prices come from /api/products — never hardcoded.
import React, { useEffect, useState } from "react";
import { useStore, DEFAULT_BIRTH, PLACEHOLDER_BIRTH } from "../store/useStore";
import { createOrder, getProducts, trackEvent, ApiError, type ProductsInfo } from "../api/client";
import { sameBirth } from "../lib/birthIdentity";

const SPREAD_LABEL: Record<string, string> = {
  celtic_cross: "Celtic Cross (10 cards)",
  tree_of_life: "Tree of Life (10 cards)",
  horseshoe: "Horseshoe (7 cards)",
  twelve_house: "Twelve Houses (12 cards)",
  planetary_seven: "Planetary Seven (7 cards)",
  elemental_balance: "Elemental Balance (5 cards)",
  shadow_integration: "Shadow Integration (4 cards)",
  transit_pressure: "Transit Pressure (4 cards)",
  creative_expression: "Creative Expression (4 cards)",
  three_card: "Self · Mirror · Shadow (3 cards)",
};

const usd = (cents: number) =>
  `$${(cents / 100).toFixed(cents % 100 ? 2 : 0)}`;

function bornLine(b: { year: number; month: number; day: number; hour: number; minute: number; tz_offset: number }) {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${b.year}-${pad(b.month)}-${pad(b.day)} ${pad(b.hour)}:${pad(b.minute)} (UTC${b.tz_offset >= 0 ? "+" : ""}${b.tz_offset})`;
}

export const ProductsPanel: React.FC = () => {
  const birth = useStore((s) => s.birth);
  const isCurrentSky = useStore((s) => s.isCurrentSky);
  const [info, setInfo] = useState<ProductsInfo | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const [spread, setSpread] = useState("celtic_cross");
  const [name, setName] = useState("");
  const [question, setQuestion] = useState("");
  const [consent, setConsent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    getProducts().then(setInfo).catch(() => setInfo(null));
  }, []);

  const ownChart =
    !!birth && !isCurrentSky &&
    !sameBirth(birth, PLACEHOLDER_BIRTH) && !sameBirth(birth, DEFAULT_BIRTH);

  const buy = async (sku: string) => {
    if (!birth) return;
    setBusy(true);
    setErr(null);
    try {
      trackEvent("order_started", { sku });
      const { url } = await createOrder({
        sku,
        spread: sku === "natal_tarot" ? spread : null,
        name: name.trim(),
        question: question.trim(),
        birth,
        consent,
      });
      window.location.href = url;
    } catch (e) {
      setErr(
        e instanceof ApiError && e.status === 503
          ? "Card payments aren't switched on right now — please try again later."
          : e instanceof ApiError && e.status === 429
            ? "Too many tries in a row — wait a minute and try again."
            : (e as Error).message || "Couldn't start checkout.",
      );
      setBusy(false);
    }
  };

  if (!info) return null;

  return (
    <div className="lib-support pricing-panel products-panel" id="products">
      <h2 className="lib-title" style={{ marginTop: 18 }}>✦ Readings, written for you</h2>
      <p className="shelf-sub">
        Everything in the observatory is free. If you want a reading to keep, Astra
        will write one for your chart alone — reviewed by hand and sent to your
        email as a designed PDF.
      </p>

      <div className="pricing-tiers">
        {info.products.map((p) => (
          <div key={p.sku} className={`pricing-tier pricing-tier--${p.sku === "grimoire" ? "oracle" : p.sku}`}>
            <div className="pricing-tier-head">
              <span className="pricing-tier-name">{p.name}</span>
              <span className="pricing-tier-price">
                {usd(p.price_cents)}
                <span className="pricing-tier-per"> once</span>
              </span>
            </div>
            <p className="pricing-tier-blurb">{p.blurb}</p>
            <ul className="product-includes">
              {p.includes.map((line) => <li key={line}>{line}</li>)}
            </ul>

            {open !== p.sku ? (
              <button
                className="pricing-buy"
                disabled={!info.card_available}
                onClick={() => { setOpen(p.sku); setErr(null); }}
              >
                {info.card_available ? "Order this reading" : "Unavailable right now"}
              </button>
            ) : !ownChart ? (
              <p className="pricing-fine">
                This reading is drawn from <b>your</b> birth chart, and the chart on screen
                isn’t yours yet. Enter your birth date, time and place first, then come
                back here.
              </p>
            ) : (
              <form
                className="product-form"
                onSubmit={(e) => { e.preventDefault(); void buy(p.sku); }}
              >
                <p className="pricing-fine">
                  For the chart on screen: <b>{bornLine(birth!)}</b>
                  {birth!.label ? ` · ${birth!.label}` : ""}. If that isn’t your birth
                  data, change it before ordering.
                </p>
                <label>
                  Your name, as you’d like it written
                  <input value={name} maxLength={80} onChange={(e) => setName(e.target.value)} required />
                </label>
                {p.spreads.length > 0 && (
                  <label>
                    Your spread
                    <select value={spread} onChange={(e) => setSpread(e.target.value)}>
                      {p.spreads.map((s) => (
                        <option key={s} value={s}>{SPREAD_LABEL[s] ?? s}</option>
                      ))}
                    </select>
                  </label>
                )}
                <label>
                  A question for the cards (optional)
                  <textarea value={question} maxLength={500} rows={2}
                    onChange={(e) => setQuestion(e.target.value)} />
                </label>
                <label className="product-consent">
                  <input type="checkbox" checked={consent} onChange={(e) => setConsent(e.target.checked)} />
                  <span>
                    I understand this is a reflective reading, not a prediction or advice,
                    and that my birth data and question are kept to write it and shared
                    with the AI writing services Astra uses (Anthropic, Google) for that
                    purpose only.
                    {p.ships && " The deck ships to the address I give at checkout."}
                  </span>
                </label>
                <button className={`pricing-buy ${busy ? "is-live" : ""}`} disabled={busy || !consent}>
                  {busy ? "Opening secure checkout…" : `Pay ${usd(p.price_cents)} with card`}
                </button>
                <button type="button" className="ghost" onClick={() => setOpen(null)}>Cancel</button>
              </form>
            )}
          </div>
        ))}
      </div>
      {err && <p className="pricing-err">{err}</p>}
      <p className="pricing-fine">
        Payment is handled by Stripe. Your reading arrives by email within seven days
        as a download link; the Grimoire’s deck is printed to order and ships after.
        Unpaid orders, and the birth data in them, are deleted after two days.
      </p>
    </div>
  );
};
