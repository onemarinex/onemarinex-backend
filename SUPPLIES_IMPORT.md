# HeyPorts Supplies local catalog import

For the connected local UI, see handoff-frontend/SUPPLIES_LOCAL.md. The browser upload and CLI share one product validator and catalog. The original downloadable HTML stays offline.

The owner fills the Products sheet in HeyPorts-Products.xlsx. Use one row per active port ID and SKU. The first row and all column positions must remain unchanged. Minimum quantity (last column) is a whole number from 1 to 9999. An older workbook without that column still imports: existing products keep their minimum and new ones get 1. Example rows live on a different sheet. Replace demonstration IDs with IDs from your local ports table. Enter a public HTTPS image link. The importer does not download images or check their availability.

## Operator steps

Use the backend virtual environment with the dependencies in requirements.txt. The standalone script needs Python 3.10 or newer with openpyxl, sqlalchemy and psycopg2-binary. Run from the directory containing the script or use its path under scripts in the repository.

1. Save a copy of the workbook and validate it offline.

    python scripts/import_supplies.py HeyPorts-Products.xlsx --validate-only

2. Configure SUPPLIES_DATABASE_URL in your local environment using a PostgreSQL URL for a development database. Use a loopback host, an explicit database name and no query parameters. Verify that the connection targets a disposable local database, including when using port forwarding. The database must already contain ports with id, name and is_active. The script does not use the application's DATABASE_URL.

3. Preview without writing. Check each listed port name, ID and count against the owner's changes.

    python scripts/import_supplies.py HeyPorts-Products.xlsx

4. If the counts match, run the same file against the same database with the apply option.

    python scripts/import_supplies.py HeyPorts-Products.xlsx --apply

5. Repeat the preview. The imported rows should now all be unchanged. For corrections, fix the workbook and repeat the preview and apply steps.

## Scope and recovery

The first apply creates the local supplies_products table if absent. The script uses a single transaction. A validation error or failed statement prevents a partial batch. A Port ID and uppercase SKU combination updates all supplied product fields. Changing either identifier creates a separate product. Rows absent from the workbook remain unchanged. To retire an item, include it with Discontinued visibility.

Back up existing local product data before a bulk change. A completed import does not retain old values. Reapply the previous workbook to restore existing values and mark any accidentally introduced products Hidden. This script does not modify Alembic or enable a store. The local runner uses the same catalog as the connected browser page. Before any production release, follow the restored-copy rehearsal and rollback steps in DEPLOYMENT.md.
