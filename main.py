from flask import Flask, request, jsonify
import pandas as pd
import os
 
app = Flask(__name__)
 
# --- Hypothèses marché (ajustables) ---
# Ratio d'achat usine (~ FOB Chine) vs prix Amazon par catégorie
PURCHASE_RATIO_BY_CAT = {
    # Beauté / FMCG : coût souvent bas vs PVP
    "Beauty & Personal Care": 0.40,
    # Maison & cuisine : marge correcte mais pas aussi agressive que beauté
    "Home & Kitchen": 0.50,
    "Kitchen & Dining": 0.50,
    # Sport / accessoires : variable selon poids
    "Sports & Outdoors": 0.52,
    # Electronique / accessoires PC : BOM + QC → coût plus élevé
    "Computers & Accessories": 0.60,
    "Electronics": 0.60,
    # Amazon Devices (accessoires, abonnements) : souvent brandé/contrôlé
    "Amazon Devices & Accessories": 0.58,
    # Auto : marge moyenne, souvent packaging robuste
    "Automotive": 0.48,
}
PURCHASE_RATIO_DEFAULT = 0.50
 
# Commission Amazon (referral fee) par catégorie (approx US)
REFERRAL_FEE_BY_CAT = {
    "Beauty & Personal Care": 0.15,
    "Home & Kitchen": 0.15,
    "Kitchen & Dining": 0.15,
    "Sports & Outdoors": 0.15,
    "Computers & Accessories": 0.08,   # électronique/PC plus bas en général
    "Electronics": 0.08,
    "Amazon Devices & Accessories": 0.08,
    "Automotive": 0.12,
}
REFERRAL_FEE_DEFAULT = 0.15
 
# Frais FBA (approx) en $ par tranche de prix (proxy taille/poids)
def fba_flat(price):
    if price < 12:   return 3.00
    if price < 20:   return 3.80
    if price < 30:   return 4.60
    if price < 45:   return 5.25
    return 6.00
 
# Divers (emballage, pertes, retours, petite logistique) en %
OTHER_FEES_PERCENT_DEFAULT = 0.05
 
 
# ---------- Helpers ----------
def purchase_ratio_for(cat: str) -> float:
    return PURCHASE_RATIO_BY_CAT.get(cat, PURCHASE_RATIO_DEFAULT)
 
def referral_fee_for(cat: str) -> float:
    return REFERRAL_FEE_BY_CAT.get(cat, REFERRAL_FEE_DEFAULT)
 
def price_value_of(p):
    if isinstance(p, dict):
        return p.get("value")
    return p
 
 
# ---------- Routes ----------
@app.route("/", methods=["GET"])
def home():
    return "API OK. Use POST /analyse", 200
 
@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200
 
 
@app.route("/analyse", methods=["POST"])
def analyse():
    try:
        data = request.get_json(force=True)
 
        # On accepte soit une liste brute, soit { products, config }
        if isinstance(data, dict) and "products" in data:
            products = data["products"]
            cfg = data.get("config") or {}
        elif isinstance(data, list):
            products = data
            cfg = {}
        else:
            return jsonify({"error": "Payload must be a list or {products, config}"}), 400
 
        # Overrides éventuels depuis config
        purchase_map = {**PURCHASE_RATIO_BY_CAT, **cfg.get("purchase_ratio_by_cat", {})}
        referral_map = {**REFERRAL_FEE_BY_CAT, **cfg.get("referral_by_cat", {})}
        other_percent = float(cfg.get("other_percent", OTHER_FEES_PERCENT_DEFAULT))
 
        # DataFrame
        df = pd.DataFrame(products)
        if "price" not in df.columns:
            return jsonify({"error": "Each product must have a 'price' field (or {price: {value: ...}})."}), 400
 
        df["price_value"] = df["price"].apply(price_value_of)
        df = df.dropna(subset=["price_value"])
        df["price_value"] = df["price_value"].astype(float)
 
        # Calculs par ligne
        def compute_row(row):
            cat = row.get("categoryName")
            price_value = float(row["price_value"])
 
            # Prix d'achat estimé par catégorie
            ratio_purchase = purchase_map.get(cat, PURCHASE_RATIO_DEFAULT)
            buy_price_china = round(price_value * ratio_purchase, 2)
 
            # Commission Amazon
            referral_rate = referral_map.get(cat, REFERRAL_FEE_DEFAULT)
            referral_fee = round(price_value * referral_rate, 2)
 
            # FBA approximatif (forfait) + autres frais %
            fba_fee_val = fba_flat(price_value)
            other_fees = round(price_value * other_percent, 2)
 
            total_cost = round(buy_price_china + referral_fee + fba_fee_val + other_fees, 2)
            profit = round(price_value - total_cost, 2)
            roi_percent = round((profit / total_cost) * 100, 1) if total_cost > 0 else 0.0
 
            return pd.Series({
                "buy_price_china": buy_price_china,
                "referral_fee": referral_fee,
                "fba_fee": fba_fee_val,
                "other_fees": other_fees,
                "total_cost": total_cost,
                "profit": profit,
                "roi_percent": roi_percent,
            })
 
        calc = df.apply(compute_row, axis=1)
        df = pd.concat([df, calc], axis=1)
 
        # Tri par ROI décroissant et limitation (ex: Top 10)
        df_sorted = df.sort_values("roi_percent", ascending=False).head(int(cfg.get("top_n", 10)))
 
        # Résumé texte lisible pour LLM / email
        lines = []
        for _, r in df_sorted.iterrows():
            lines.append(
                f"{r.get('name','(sans nom)')} | Cat: {r.get('categoryName','-')} | "
                f"Prix: {r['price_value']:.2f}$ | Achat: {r['buy_price_china']:.2f}$ | "
                f"FBA: {r['fba_fee']:.2f}$ | Fees: {r['referral_fee']:.2f}$ + {r['other_fees']:.2f}$ | "
                f"Marge: {r['profit']:.2f}$ | ROI: {r['roi_percent']:.1f}% | "
                f"Notes: {r.get('stars','-')}⭐ ({r.get('reviewsCount','-')} avis)"
            )
        summary_text = "\n".join(lines)
 
        # HTML report
        html_rows = []
        for _, r in df_sorted.iterrows():
            img = r.get("thumbnailUrl", "")
            name = r.get("name", "")
            url = r.get("url", "#")
            stars = r.get("stars", "-")
            reviews = r.get("reviewsCount", "-")
            html_rows.append(f"""
<tr>
<td><img src="{img}" width="60"/></td>
<td><a href="{url}" target="_blank">{name}</a><br/><small>{r.get('categoryName','-')}</small></td>
<td>{r['price_value']:.2f} $</td>
<td>{r['buy_price_china']:.2f} $</td>
<td>
<div>Marge: <strong>{r['profit']:.2f} $</strong></div>
<div>ROI: <strong>{r['roi_percent']:.1f} %</strong></div>
</td>
<td>
<div>FBA: {r['fba_fee']:.2f} $</div>
<div>Comm.: {r['referral_fee']:.2f} $</div>
<div>Autres: {r['other_fees']:.2f} $</div>
</td>
<td>{stars} ⭐ ({reviews} avis)</td>
</tr>
            """)
 
        html_report = f"""
<h2>Top Produits – Estimation rentabilité (catégories)</h2>
<table border="1" cellpadding="6" cellspacing="0" style="border-collapse:collapse;">
<tr style="background:#f6f6f6;">
<th>Image</th>
<th>Produit</th>
<th>Prix Amazon</th>
<th>Prix Achat (estim.)</th>
<th>Marge & ROI</th>
<th>Détail frais</th>
<th>Notes & Avis</th>
</tr>
          {''.join(html_rows)}
</table>
<p style="color:#666;font-size:12px;margin-top:8px;">
          Hypothèses : coût usine par catégorie, commission Amazon par catégorie, FBA forfaitaire par tranche de prix, autres frais {int(other_percent*100)}%.
          Ces chiffres sont des estimations destinées au tri initial.
</p>
        """
 
        # Sortie API
        results = []
        for _, r in df_sorted.iterrows():
            results.append({
                "name": r.get("name"),
                "category": r.get("categoryName"),
                "price_amazon": round(r["price_value"], 2),
                "buy_price_china": r["buy_price_china"],
                "fba_fee": r["fba_fee"],
                "referral_fee": r["referral_fee"],
                "other_fees": r["other_fees"],
                "total_cost": r["total_cost"],
                "profit": r["profit"],
                "roi_percent": r["roi_percent"],
                "stars": r.get("stars"),
                "reviewsCount": r.get("reviewsCount"),
                "asin": r.get("asin"),
                "url": r.get("url"),
                "thumbnailUrl": r.get("thumbnailUrl"),
            })
 
        return jsonify({
            "summary_text": summary_text,   # pratique pour le prompt LLM
            "summary_data": results,        # structuré
            "html_report": html_report      # prêt pour l'email
        }), 200
 
    except Exception as e:
        return jsonify({"error": str(e)}), 500
 
 
if __name__ == "__main__":
    # Railway fournit PORT en variable d'env
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
