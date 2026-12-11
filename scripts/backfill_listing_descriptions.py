"""One-off backfill: give every published MercadoLibre listing the
description its listing draft already holds. Until 2026-12-11 the
publisher built a description in each draft but never sent it, so buyers
asked what the specs answer ("does the fan oscillate?").

Only listings with no description on MercadoLibre are touched; one that
already has text (written by hand, say) is left alone. Dry run by default.

Usage:
    python scripts/backfill_listing_descriptions.py           # preview
    python scripts/backfill_listing_descriptions.py --confirm # write
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.core.database import SessionLocal, init_db  # noqa: E402
from backend.app.integrations.mercadolibre import MercadoLibreAdapter  # noqa: E402
from backend.app.models.listing_draft import ListingDraft  # noqa: E402
from backend.app.models.marketplace import MarketplaceProduct  # noqa: E402
from backend.app.models.opportunity import Opportunity  # noqa: E402
from backend.app.services import listing_service  # noqa: E402


def main(confirm: bool) -> int:
    init_db()
    done = skipped = failed = 0
    with SessionLocal() as db, MercadoLibreAdapter(db) as ml:
        if not ml.authenticate():
            print("No se pudo autenticar con MercadoLibre.")
            return 1
        listings = (
            db.query(MarketplaceProduct).filter(MarketplaceProduct.external_id.isnot(None)).all()
        )
        for listing in listings:
            draft = (
                db.query(ListingDraft)
                .join(Opportunity, Opportunity.id == ListingDraft.opportunity_id)
                .filter(Opportunity.product_id == listing.product_id)
                .filter(ListingDraft.description.isnot(None))
                .order_by(ListingDraft.updated_at.desc())
                .first()
            )
            if draft is None:
                print(f"SIN BORRADOR  {listing.external_id}")
                skipped += 1
                continue
            response = ml._client.get(  # noqa: SLF001 — read-only check
                f"/items/{listing.external_id}/description",
                headers={"Authorization": f"Bearer {ml._access_token}"},  # noqa: SLF001
            )
            if response.status_code == 200 and response.json().get("plain_text", "").strip():
                skipped += 1
                continue
            text = listing_service.listing_description(draft.description)
            if not confirm:
                print(f"AGREGARÍA  {listing.external_id} ({len(text)} caracteres)")
                done += 1
                continue
            try:
                ml.set_description(listing.external_id, text)
                print(f"AGREGADA  {listing.external_id}")
                done += 1
            except RuntimeError as exc:
                print(f"ERROR  {listing.external_id}: {exc}")
                failed += 1
    verb = "Agregadas" if confirm else "Por agregar"
    print(f"{verb}: {done}  Omitidas: {skipped}  Errores: {failed}")
    return 0


if __name__ == "__main__":
    sys.exit(main("--confirm" in sys.argv))
