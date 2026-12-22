"""
Database module for storing campaign data locally.
Uses SQLite for lightweight, serverless storage.
"""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, date, timezone
from pathlib import Path
from typing import List, Optional
import json

DATABASE_PATH = Path(__file__).parent.parent / "data" / "campaigns.db"

# action: set_bid | include | exclude | remove_node
# prior_state: JSON {"node": "absent"|"excluded"|"biddable", "bid": float|null}, used by revert
# resolution: resolved | superseded, for failed/conflict changes that no longer need attention
BID_CHANGES_SCHEMA = """
    CREATE TABLE IF NOT EXISTS {table} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id TEXT NOT NULL,
        ad_group_id TEXT NOT NULL,
        product_id TEXT NOT NULL,
        action TEXT NOT NULL DEFAULT 'set_bid',
        old_max_cpc REAL,
        new_max_cpc REAL,
        prior_state TEXT,
        group_id TEXT,
        reason TEXT,
        source TEXT NOT NULL DEFAULT 'claude',
        reverts_id INTEGER,
        status TEXT NOT NULL DEFAULT 'pending',
        error TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        applied_at TIMESTAMP,
        resolution TEXT,
        resolution_note TEXT,
        resolved_at TIMESTAMP
    )
"""


@contextmanager
def get_db_connection():
    """Context manager for database connections."""
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DATABASE_PATH))
    conn.row_factory = sqlite3.Row  # Enable column access by name
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_database():
    """Initialize database schema."""
    with get_db_connection() as conn:
        cursor = conn.cursor()

        # Campaigns table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS campaigns (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                status TEXT NOT NULL,
                platform TEXT DEFAULT 'google_ads',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Campaign metrics table (time series data)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS campaign_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NOT NULL,
                date DATE NOT NULL,
                metric_name TEXT NOT NULL,
                value REAL NOT NULL,
                unit TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE,
                UNIQUE(campaign_id, date, metric_name)
            )
        """)

        # Create indexes for performance
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_campaign_metrics_campaign_date
            ON campaign_metrics(campaign_id, date DESC)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_campaign_metrics_metric_name
            ON campaign_metrics(metric_name)
        """)

        # Sync log table to track data updates
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sync_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                campaigns_count INTEGER,
                metrics_count INTEGER,
                status TEXT,
                error_message TEXT
            )
        """)

        # Shopify daily metrics table (aggregated revenue and costs by date)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS shopify_daily_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date DATE NOT NULL UNIQUE,
                revenue REAL DEFAULT 0,
                shipping_revenue REAL DEFAULT 0,
                shipping_cost REAL DEFAULT 0,
                order_count INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Create index for date lookups
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_shopify_daily_metrics_date
            ON shopify_daily_metrics(date DESC)
        """)

        # Shopify orders table (individual order records)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS shopify_orders (
                id TEXT PRIMARY KEY,
                order_number INTEGER NOT NULL,
                order_date DATE NOT NULL,
                customer_email TEXT,
                subtotal REAL NOT NULL,
                total_price REAL NOT NULL,
                shipping_charged REAL DEFAULT 0,
                shipping_cost_estimated REAL,
                currency TEXT DEFAULT 'USD',
                financial_status TEXT,
                fulfillment_status TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_shopify_orders_date
            ON shopify_orders(order_date DESC)
        """)

        # Shopify order items table (line items per order)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS shopify_order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT NOT NULL,
                product_id TEXT,
                variant_id TEXT,
                product_title TEXT NOT NULL,
                variant_title TEXT,
                quantity INTEGER NOT NULL,
                price REAL NOT NULL,
                total REAL NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (order_id) REFERENCES shopify_orders(id) ON DELETE CASCADE
            )
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_shopify_order_items_order
            ON shopify_order_items(order_id)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_shopify_order_items_title
            ON shopify_order_items(product_title)
        """)

        # Shipping profiles table (user-defined shipping rules)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS shipping_profiles (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT,
                priority INTEGER NOT NULL,
                is_active BOOLEAN DEFAULT 1,
                is_default BOOLEAN DEFAULT 0,
                match_conditions TEXT NOT NULL,
                cost_rules TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_shipping_profiles_priority
            ON shipping_profiles(priority ASC)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_shipping_profiles_active
            ON shipping_profiles(is_active)
        """)

        # Order shipping calculations table (audit trail)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS order_shipping_calculations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT NOT NULL,
                profile_id TEXT,
                calculated_cost REAL NOT NULL,
                calculation_details TEXT,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (order_id) REFERENCES shopify_orders(id) ON DELETE CASCADE,
                FOREIGN KEY (profile_id) REFERENCES shipping_profiles(id) ON DELETE SET NULL
            )
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_order_shipping_calc_order
            ON order_shipping_calculations(order_id)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_order_shipping_calc_date
            ON order_shipping_calculations(applied_at DESC)
        """)

        # Settings table for storing configuration (like Shopify credentials)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                encrypted BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Shopping products table (one row per product-campaign combination)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS shopping_products (
                product_id TEXT NOT NULL,
                product_title TEXT NOT NULL,
                campaign_id TEXT NOT NULL,
                campaign_name TEXT,
                ad_group_id TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (product_id, campaign_id)
            )
        """)

        # Product metrics table (time series data for Shopping products per campaign)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS product_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id TEXT NOT NULL,
                campaign_id TEXT NOT NULL,
                date DATE NOT NULL,
                metric_name TEXT NOT NULL,
                value REAL NOT NULL,
                unit TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (product_id, campaign_id) REFERENCES shopping_products(product_id, campaign_id) ON DELETE CASCADE,
                UNIQUE(product_id, campaign_id, date, metric_name)
            )
        """)

        # Create indexes for product metrics performance
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_product_metrics_product_campaign_date
            ON product_metrics(product_id, campaign_id, date DESC)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_product_metrics_metric_name
            ON product_metrics(metric_name)
        """)

        # Migration: Add ad_group_id column to shopping_products if it doesn't exist
        try:
            cursor.execute("SELECT ad_group_id FROM shopping_products LIMIT 1")
        except sqlite3.OperationalError:
            # Column doesn't exist, add it
            cursor.execute("ALTER TABLE shopping_products ADD COLUMN ad_group_id TEXT")
            print("✓ Migration: Added ad_group_id column to shopping_products table")

        # Migration: current max CPC bid per product, as reported by the Google Ads script
        for column, col_type in (("max_cpc", "REAL"), ("max_cpc_updated_at", "TIMESTAMP")):
            try:
                cursor.execute(f"SELECT {column} FROM shopping_products LIMIT 1")
            except sqlite3.OperationalError:
                cursor.execute(f"ALTER TABLE shopping_products ADD COLUMN {column} {col_type}")
                print(f"✓ Migration: Added {column} column to shopping_products table")

        # Queue + audit log of catalog changes (bids and campaign membership),
        # applied by the Google Ads script
        cursor.execute(BID_CHANGES_SCHEMA.format(table="bid_changes"))
        existing_cols = {r[1] for r in cursor.execute("PRAGMA table_info(bid_changes)")}
        if "action" not in existing_cols:
            # Rebuild: new columns, and new_max_cpc becomes nullable (excludes have no bid)
            cursor.execute(BID_CHANGES_SCHEMA.format(table="bid_changes_migrated"))
            cursor.execute("""
                INSERT INTO bid_changes_migrated (id, campaign_id, ad_group_id, product_id, action, old_max_cpc,
                    new_max_cpc, reason, source, reverts_id, status, error, created_at, applied_at)
                SELECT id, campaign_id, ad_group_id, product_id, 'set_bid', old_max_cpc,
                    new_max_cpc, reason, source, reverts_id, status, error, created_at, applied_at
                FROM bid_changes
            """)
            cursor.execute("DROP TABLE bid_changes")
            cursor.execute("ALTER TABLE bid_changes_migrated RENAME TO bid_changes")
            print("✓ Migration: bid_changes now supports membership actions and resolutions")
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_bid_changes_status
            ON bid_changes(status, created_at)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_bid_changes_target
            ON bid_changes(ad_group_id, product_id)
        """)

        # Current Shopping campaign/ad group structure and item membership,
        # replaced wholesale by each Google Ads script snapshot
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS shopping_ad_groups (
                ad_group_id TEXT PRIMARY KEY,
                ad_group_name TEXT,
                ad_group_status TEXT,
                campaign_id TEXT NOT NULL,
                campaign_name TEXT,
                campaign_status TEXT,
                snapshot_at TIMESTAMP NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS campaign_membership (
                ad_group_id TEXT NOT NULL,
                product_id TEXT NOT NULL,
                campaign_id TEXT NOT NULL,
                state TEXT NOT NULL,
                max_cpc REAL,
                snapshot_at TIMESTAMP NOT NULL,
                PRIMARY KEY (ad_group_id, product_id)
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_campaign_membership_product
            ON campaign_membership(product_id)
        """)

        # Migration: Convert average_cpc to cpc with proper unit and value conversion
        # This migration should only run once, so we check if any old average_cpc records exist

        # Check product metrics
        cursor.execute("SELECT COUNT(*) FROM product_metrics WHERE metric_name = 'average_cpc'")
        product_avg_cpc_count = cursor.fetchone()[0]

        if product_avg_cpc_count > 0:
            print(f"✓ Migration: Found {product_avg_cpc_count} average_cpc records in products, cleaning up...")
            cursor.execute("DELETE FROM product_metrics WHERE metric_name = 'average_cpc'")
            print(f"✓ Migration: Deleted product average_cpc records (will be re-inserted as 'cpc' on next data sync)")

        # Check campaign metrics
        cursor.execute("SELECT COUNT(*) FROM campaign_metrics WHERE metric_name = 'average_cpc'")
        campaign_avg_cpc_count = cursor.fetchone()[0]

        if campaign_avg_cpc_count > 0:
            print(f"✓ Migration: Found {campaign_avg_cpc_count} average_cpc records in campaigns, cleaning up...")
            cursor.execute("DELETE FROM campaign_metrics WHERE metric_name = 'average_cpc'")
            print(f"✓ Migration: Deleted campaign average_cpc records (will be re-inserted as 'cpc' on next data sync)")

        conn.commit()


class CampaignDatabase:
    """Database operations for campaign data."""

    @staticmethod
    def upsert_campaign(campaign_id: str, name: str, status: str, platform: str = "google_ads"):
        """Insert or update a campaign."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO campaigns (id, name, status, platform, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    status = excluded.status,
                    platform = excluded.platform,
                    updated_at = CURRENT_TIMESTAMP
            """, (campaign_id, name, status, platform))

    @staticmethod
    def upsert_metric(campaign_id: str, date_value: str, metric_name: str, value: float, unit: str):
        """Insert or update a metric data point."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO campaign_metrics (campaign_id, date, metric_name, value, unit)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(campaign_id, date, metric_name) DO UPDATE SET
                    value = excluded.value,
                    unit = excluded.unit,
                    created_at = CURRENT_TIMESTAMP
            """, (campaign_id, date_value, metric_name, value, unit))

    @staticmethod
    def get_all_campaigns() -> List[dict]:
        """Get all campaigns with their latest metrics."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT DISTINCT
                    c.id,
                    c.name,
                    c.status,
                    c.platform,
                    c.updated_at
                FROM campaigns c
                ORDER BY c.name
            """)
            campaigns = []
            for row in cursor.fetchall():
                campaign = dict(row)

                # Get latest metrics for this campaign
                campaign['metrics'] = CampaignDatabase.get_latest_metrics(campaign['id'])
                campaigns.append(campaign)

            return campaigns

    @staticmethod
    def get_latest_metrics(campaign_id: str) -> List[dict]:
        """Get aggregated metrics for the last 7 days for a campaign."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT
                    metric_name as name,
                    CASE
                        WHEN metric_name = 'ctr' THEN AVG(value)
                        ELSE SUM(value)
                    END as value,
                    unit
                FROM campaign_metrics
                WHERE campaign_id = ?
                    AND date >= date('now', 'localtime', '-7 days')
                GROUP BY metric_name, unit
                ORDER BY metric_name
            """, (campaign_id,))

            return [dict(row) for row in cursor.fetchall()]

    @staticmethod
    def get_campaign_time_series(campaign_id: str, metric_name: str, days: int = 30) -> dict:
        """Get time series data for a specific metric."""
        with get_db_connection() as conn:
            cursor = conn.cursor()

            # Get campaign info
            cursor.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,))
            campaign_row = cursor.fetchone()
            if not campaign_row:
                return None

            campaign = dict(campaign_row)

            # Get metric data points for last N days
            # Use '-(days-1) days' so we get exactly N days: today, yesterday, ..., N-1 days ago
            cursor.execute("""
                SELECT
                    date,
                    value,
                    unit
                FROM campaign_metrics
                WHERE campaign_id = ? AND metric_name = ?
                    AND date >= date('now', 'localtime', ?)
                ORDER BY date ASC
            """, (campaign_id, metric_name, f'-{days - 1} days'))

            data_points = [dict(row) for row in cursor.fetchall()]

            return {
                "campaign_id": campaign['id'],
                "campaign_name": campaign['name'],
                "metric_name": metric_name,
                "unit": data_points[0]['unit'] if data_points else "",
                "data_points": data_points
            }

    @staticmethod
    def get_all_campaigns_time_series(metric_name: str, days: int = 30) -> List[dict]:
        """Get time series data for all campaigns for a specific metric."""
        with get_db_connection() as conn:
            cursor = conn.cursor()

            # Get all campaigns
            cursor.execute("SELECT id, name, status FROM campaigns WHERE status = 'ENABLED' ORDER BY name")
            campaigns = cursor.fetchall()

            result = []
            for campaign in campaigns:
                campaign_id = campaign['id']
                campaign_name = campaign['name']

                # Get metric data points for this campaign
                cursor.execute("""
                    SELECT
                        date,
                        value,
                        unit
                    FROM campaign_metrics
                    WHERE campaign_id = ? AND metric_name = ?
                        AND date >= date('now', 'localtime', ?)
                    ORDER BY date ASC
                """, (campaign_id, metric_name, f'-{days} days'))

                data_points = [dict(row) for row in cursor.fetchall()]

                if data_points:  # Only include campaigns with data
                    result.append({
                        "campaign_id": campaign_id,
                        "campaign_name": campaign_name,
                        "metric_name": metric_name,
                        "unit": data_points[0]['unit'] if data_points else "",
                        "data_points": data_points
                    })

            return result

    @staticmethod
    def get_monthly_spend(months: int = 12, start_date: str = None) -> list:
        """Get monthly aggregated ad spend across all campaigns."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            if start_date:
                cursor.execute("""
                    SELECT
                        strftime('%Y-%m', date) as month,
                        SUM(value) as spend
                    FROM campaign_metrics
                    WHERE metric_name = 'spend'
                        AND date >= ?
                    GROUP BY strftime('%Y-%m', date)
                    ORDER BY month ASC
                """, (start_date,))
            else:
                cursor.execute("""
                    SELECT
                        strftime('%Y-%m', date) as month,
                        SUM(value) as spend
                    FROM campaign_metrics
                    WHERE metric_name = 'spend'
                        AND date >= date('now', 'localtime', ?)
                    GROUP BY strftime('%Y-%m', date)
                    ORDER BY month ASC
                """, (f'-{months} months',))
            return [dict(row) for row in cursor.fetchall()]

    @staticmethod
    def get_all_metrics_time_series(campaign_id: str, days: int = 30) -> dict:
        """Get time series data for all metrics of a campaign."""
        with get_db_connection() as conn:
            cursor = conn.cursor()

            # Get all unique metric names for this campaign
            cursor.execute("""
                SELECT DISTINCT metric_name
                FROM campaign_metrics
                WHERE campaign_id = ?
            """, (campaign_id,))

            metric_names = [row['metric_name'] for row in cursor.fetchall()]

            result = {}
            for metric_name in metric_names:
                result[metric_name] = CampaignDatabase.get_campaign_time_series(
                    campaign_id, metric_name, days
                )

            return result

    @staticmethod
    def log_sync(campaigns_count: int, metrics_count: int, status: str = "success", error: str = None):
        """Log a data sync event."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO sync_log (campaigns_count, metrics_count, status, error_message)
                VALUES (?, ?, ?, ?)
            """, (campaigns_count, metrics_count, status, error))

    @staticmethod
    def get_last_sync() -> Optional[dict]:
        """Get information about the last successful sync."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT *
                FROM sync_log
                WHERE status = 'success'
                ORDER BY synced_at DESC
                LIMIT 1
            """)
            row = cursor.fetchone()
            return dict(row) if row else None

    @staticmethod
    def bulk_upsert_from_script(data: dict):
        """
        Bulk upsert data received from Google Ads Script.

        Expected data format:
        {
            "campaigns": [
                {
                    "id": "123",
                    "name": "Campaign Name",
                    "status": "ENABLED",
                    "metrics": [
                        {"date": "2025-12-25", "name": "spend", "value": 100.50, "unit": "USD"},
                        {"date": "2025-12-25", "name": "clicks", "value": 50, "unit": "count"}
                    ]
                }
            ]
        }
        """
        campaigns_count = 0
        metrics_count = 0

        try:
            for campaign in data.get("campaigns", []):
                # Upsert campaign
                CampaignDatabase.upsert_campaign(
                    campaign_id=campaign['id'],
                    name=campaign['name'],
                    status=campaign['status'],
                    platform=campaign.get('platform', 'google_ads')
                )
                campaigns_count += 1

                # Group metrics by date for CPC backfilling
                metrics_by_date = {}
                for metric in campaign.get('metrics', []):
                    date_value = metric['date']
                    if date_value not in metrics_by_date:
                        metrics_by_date[date_value] = []
                    metrics_by_date[date_value].append(metric)

                # Process each date's metrics
                for date_value, date_metrics in metrics_by_date.items():
                    has_cpc = False
                    has_clicks = False
                    clicks_value = 0

                    # First pass: upsert all metrics and check for CPC/clicks
                    for metric in date_metrics:
                        metric_name = metric['name']
                        metric_value = float(metric['value'])
                        metric_unit = metric['unit']

                        if metric_name == 'average_cpc':
                            has_cpc = True
                            # Convert from micros (count) to USD
                            metric_name = 'cpc'
                            if metric_unit == 'count':  # Still in micros
                                metric_value = metric_value / 1000000
                                metric_unit = 'USD'
                        elif metric_name == 'clicks':
                            has_clicks = True
                            clicks_value = metric_value

                        CampaignDatabase.upsert_metric(
                            campaign_id=campaign['id'],
                            date_value=date_value,
                            metric_name=metric_name,
                            value=metric_value,
                            unit=metric_unit
                        )
                        metrics_count += 1

                    # If we have clicks=0 but no CPC, add CPC=0
                    if has_clicks and clicks_value == 0 and not has_cpc:
                        CampaignDatabase.upsert_metric(
                            campaign_id=campaign['id'],
                            date_value=date_value,
                            metric_name='cpc',
                            value=0.0,
                            unit='USD'
                        )
                        metrics_count += 1

            # Log successful sync
            CampaignDatabase.log_sync(campaigns_count, metrics_count, "success")

            return {
                "success": True,
                "campaigns_processed": campaigns_count,
                "metrics_processed": metrics_count
            }

        except Exception as e:
            # Log failed sync
            CampaignDatabase.log_sync(campaigns_count, metrics_count, "error", str(e))
            raise


class ShopifyDatabase:
    """Database operations for Shopify revenue data."""

    @staticmethod
    def upsert_daily_metrics(date_value: str, revenue: float, shipping_revenue: float,
                            shipping_cost: float, order_count: int):
        """Insert or update Shopify metrics for a specific date."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO shopify_daily_metrics
                (date, revenue, shipping_revenue, shipping_cost, order_count, updated_at)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(date) DO UPDATE SET
                    revenue = excluded.revenue,
                    shipping_revenue = excluded.shipping_revenue,
                    shipping_cost = excluded.shipping_cost,
                    order_count = excluded.order_count,
                    updated_at = CURRENT_TIMESTAMP
            """, (date_value, revenue, shipping_revenue, shipping_cost, order_count))

    @staticmethod
    def get_metrics_summary(days: int = 7) -> dict:
        """Get aggregated Shopify metrics for the last N days."""
        with get_db_connection() as conn:
            cursor = conn.cursor()

            # Query individual orders directly - no need for pre-aggregated table
            # Use '-(days-1) days' so we get exactly N days: today, yesterday, ..., N-1 days ago
            cursor.execute("""
                SELECT
                    SUM(subtotal) as total_revenue,
                    SUM(shipping_charged) as total_shipping_revenue,
                    SUM(shipping_cost_estimated) as total_shipping_cost_estimated,
                    COUNT(*) as total_orders
                FROM shopify_orders
                WHERE order_date >= date('now', 'localtime', ?)
            """, (f'-{days - 1} days',))

            row = cursor.fetchone()
            if not row or row['total_revenue'] is None:
                return {
                    "total_revenue": 0,
                    "total_shipping_revenue": 0,
                    "total_shipping_cost": 0,
                    "total_orders": 0
                }

            return {
                "total_revenue": row['total_revenue'] or 0,
                "total_shipping_revenue": row['total_shipping_revenue'] or 0,
                "total_shipping_cost": row['total_shipping_cost_estimated'] or 0,
                "total_orders": row['total_orders'] or 0
            }

    @staticmethod
    def get_time_series(metric_name: str, days: int = 30) -> List[dict]:
        """Get time series data for a specific Shopify metric by aggregating orders."""
        with get_db_connection() as conn:
            cursor = conn.cursor()

            # Use '-(days-1) days' so we get exactly N days: today, yesterday, ..., N-1 days ago
            days_param = f'-{days - 1} days'

            # Map metric name to aggregation query
            if metric_name == 'revenue':
                query = """
                    SELECT order_date as date, SUM(subtotal) as value
                    FROM shopify_orders
                    WHERE order_date >= date('now', 'localtime', ?)
                    GROUP BY order_date
                    ORDER BY date ASC
                """
            elif metric_name == 'shipping_revenue':
                query = """
                    SELECT order_date as date, SUM(shipping_charged) as value
                    FROM shopify_orders
                    WHERE order_date >= date('now', 'localtime', ?)
                    GROUP BY order_date
                    ORDER BY date ASC
                """
            elif metric_name == 'shipping_cost':
                query = """
                    SELECT order_date as date, SUM(shipping_cost_estimated) as value
                    FROM shopify_orders
                    WHERE order_date >= date('now', 'localtime', ?) AND shipping_cost_estimated IS NOT NULL
                    GROUP BY order_date
                    ORDER BY date ASC
                """
            elif metric_name == 'orders':
                query = """
                    SELECT order_date as date, COUNT(*) as value
                    FROM shopify_orders
                    WHERE order_date >= date('now', 'localtime', ?)
                    GROUP BY order_date
                    ORDER BY date ASC
                """
            else:
                query = """
                    SELECT order_date as date, SUM(subtotal) as value
                    FROM shopify_orders
                    WHERE order_date >= date('now', 'localtime', ?)
                    GROUP BY order_date
                    ORDER BY date ASC
                """

            cursor.execute(query, (days_param,))
            return [dict(row) for row in cursor.fetchall()]

    @staticmethod
    def get_monthly_summary(months: int = 12, start_date: str = None) -> list:
        """Get monthly aggregated revenue, shipping, order, and COGS data.

        COGS is calculated per order based on the shipping profile applied:
        - If the profile name contains 'plug' (case-insensitive): COGS = subtotal / 7
        - Otherwise (including orders with no profile): COGS = subtotal / 3
        """
        with get_db_connection() as conn:
            cursor = conn.cursor()
            # Use a subquery to get the most recent shipping calculation per order
            base_query = """
                SELECT
                    strftime('%Y-%m', o.order_date) as month,
                    SUM(o.subtotal) as revenue,
                    SUM(o.shipping_charged) as shipping_revenue,
                    SUM(o.shipping_cost_estimated) as shipping_cost,
                    COUNT(*) as order_count,
                    SUM(
                        CASE
                            WHEN LOWER(p.name) LIKE '%plug%' THEN o.subtotal / 7.0
                            ELSE o.subtotal / 3.0
                        END
                    ) as cogs
                FROM shopify_orders o
                LEFT JOIN (
                    SELECT order_id, profile_id
                    FROM order_shipping_calculations
                    WHERE id IN (
                        SELECT MAX(id) FROM order_shipping_calculations GROUP BY order_id
                    )
                ) c ON o.id = c.order_id
                LEFT JOIN shipping_profiles p ON c.profile_id = p.id
            """
            if start_date:
                cursor.execute(
                    base_query + """
                    WHERE o.order_date >= ?
                    GROUP BY strftime('%Y-%m', o.order_date)
                    ORDER BY month ASC
                    """, (start_date,))
            else:
                cursor.execute(
                    base_query + """
                    WHERE o.order_date >= date('now', 'localtime', ?)
                    GROUP BY strftime('%Y-%m', o.order_date)
                    ORDER BY month ASC
                    """, (f'-{months} months',))
            return [dict(row) for row in cursor.fetchall()]

    @staticmethod
    def get_product_sales(start_date: str) -> list:
        """Get product-level sales aggregated since start_date.

        Returns rows grouped by product_title + variant_title with
        total quantity sold and gross revenue.
        """
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT
                    i.product_title,
                    SUM(i.quantity) as total_quantity,
                    SUM(i.total) as gross_revenue
                FROM shopify_order_items i
                JOIN shopify_orders o ON i.order_id = o.id
                WHERE o.order_date >= ?
                GROUP BY i.product_title
                ORDER BY gross_revenue DESC
            """, (start_date,))
            return [dict(row) for row in cursor.fetchall()]

    @staticmethod
    def get_plug_plant_counts(start_date: str) -> list:
        """Get individual plant counts for 2" Plug products since start_date.

        Multiplies order quantity by the pack size encoded in the variant title:
        40 Pack=40, 20 Pack=20, 10 Pack=10, 4 Pack=4, everything else=1.
        """
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT
                    i.product_title,
                    SUM(
                        i.quantity * CASE
                            WHEN i.variant_title LIKE '40 Pack%' THEN 40
                            WHEN i.variant_title LIKE '20 Pack%' THEN 20
                            WHEN i.variant_title LIKE '10 Pack%' THEN 10
                            WHEN i.variant_title LIKE '4 Pack%' THEN 4
                            ELSE 1
                        END
                    ) as individual_plants,
                    SUM(i.total) as gross_revenue
                FROM shopify_order_items i
                JOIN shopify_orders o ON i.order_id = o.id
                WHERE o.order_date >= ?
                  AND i.product_title LIKE '%2" Plug%'
                GROUP BY i.product_title
                ORDER BY individual_plants DESC
            """, (start_date,))
            return [dict(row) for row in cursor.fetchall()]

    @staticmethod
    def get_plug_order_brackets(start_date: str) -> dict:
        """Count orders by total 2" Plug plant quantity bracket since start_date."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT
                    SUM(CASE WHEN order_plants <= 4              THEN 1 ELSE 0 END) AS four_or_less,
                    SUM(CASE WHEN order_plants BETWEEN 5 AND 10  THEN 1 ELSE 0 END) AS five_to_ten,
                    SUM(CASE WHEN order_plants BETWEEN 11 AND 20 THEN 1 ELSE 0 END) AS eleven_to_twenty,
                    SUM(CASE WHEN order_plants BETWEEN 21 AND 40 THEN 1 ELSE 0 END) AS twenty_one_to_forty,
                    SUM(CASE WHEN order_plants > 40              THEN 1 ELSE 0 END) AS over_forty,
                    COUNT(*) AS total
                FROM (
                    SELECT
                        o.id,
                        SUM(i.quantity * CASE
                            WHEN i.variant_title LIKE '40 Pack%' THEN 40
                            WHEN i.variant_title LIKE '20 Pack%' THEN 20
                            WHEN i.variant_title LIKE '10 Pack%' THEN 10
                            WHEN i.variant_title LIKE '4 Pack%'  THEN 4
                            ELSE 1
                        END) AS order_plants
                    FROM shopify_order_items i
                    JOIN shopify_orders o ON i.order_id = o.id
                    WHERE o.order_date >= ?
                      AND i.product_title LIKE '%2" Plug%'
                    GROUP BY o.id
                )
            """, (start_date,))
            row = cursor.fetchone()
            if row is None:
                return {"4_or_less": 0, "5_to_10": 0, "11_to_20": 0, "21_to_40": 0, "over_40": 0, "total": 0}
            return {
                "4_or_less": row["four_or_less"]       or 0,
                "5_to_10":   row["five_to_ten"]         or 0,
                "11_to_20":  row["eleven_to_twenty"]    or 0,
                "21_to_40":  row["twenty_one_to_forty"] or 0,
                "over_40":   row["over_forty"]           or 0,
                "total":     row["total"]                or 0,
            }

    @staticmethod
    def get_pick_list(order_numbers: List[int]) -> dict:
        """Aggregate line items across a list of order numbers.

        Returns combined quantities per product+variant and the set of
        order numbers that were actually found in the database.
        """
        if not order_numbers:
            return {"items": [], "found": []}

        with get_db_connection() as conn:
            cursor = conn.cursor()
            placeholders = ",".join("?" * len(order_numbers))

            # Aggregate items
            cursor.execute(f"""
                SELECT
                    i.product_title,
                    i.variant_title,
                    SUM(i.quantity) as total_quantity
                FROM shopify_order_items i
                JOIN shopify_orders o ON i.order_id = o.id
                WHERE o.order_number IN ({placeholders})
                GROUP BY i.product_title, i.variant_title
                ORDER BY i.product_title, i.variant_title
            """, order_numbers)
            items = [dict(row) for row in cursor.fetchall()]

            # Which order numbers were found
            cursor.execute(f"""
                SELECT DISTINCT order_number
                FROM shopify_orders
                WHERE order_number IN ({placeholders})
            """, order_numbers)
            found = [row[0] for row in cursor.fetchall()]

            return {"items": items, "found": found}

    @staticmethod
    def bulk_upsert_from_orders(orders_data: List[dict]):
        """
        Bulk upsert Shopify order data.

        Expected format:
        [
            {
                "date": "2025-12-25",
                "revenue": 150.00,
                "shipping_revenue": 10.00,
                "shipping_cost": 5.50,
                "order_count": 3
            }
        ]
        """
        records_count = 0

        try:
            for day_data in orders_data:
                ShopifyDatabase.upsert_daily_metrics(
                    date_value=day_data['date'],
                    revenue=float(day_data.get('revenue', 0)),
                    shipping_revenue=float(day_data.get('shipping_revenue', 0)),
                    shipping_cost=float(day_data.get('shipping_cost', 0)),
                    order_count=int(day_data.get('order_count', 0))
                )
                records_count += 1

            return {
                "success": True,
                "records_processed": records_count
            }

        except Exception as e:
            raise Exception(f"Failed to bulk upsert Shopify data: {str(e)}")


class ShippingDatabase:
    """Database operations for shipping rules and order-level data."""

    @staticmethod
    def upsert_order(order_data: dict):
        """Insert or update a Shopify order."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO shopify_orders (
                    id, order_number, order_date, customer_email,
                    subtotal, total_price, shipping_charged,
                    currency, financial_status, fulfillment_status,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET
                    order_number = excluded.order_number,
                    order_date = excluded.order_date,
                    customer_email = excluded.customer_email,
                    subtotal = excluded.subtotal,
                    total_price = excluded.total_price,
                    shipping_charged = excluded.shipping_charged,
                    currency = excluded.currency,
                    financial_status = excluded.financial_status,
                    fulfillment_status = excluded.fulfillment_status,
                    updated_at = CURRENT_TIMESTAMP
            """, (
                order_data['id'],
                order_data['order_number'],
                order_data['order_date'],
                order_data.get('customer_email'),
                order_data['subtotal'],
                order_data['total_price'],
                order_data.get('shipping_charged', 0),
                order_data.get('currency', 'USD'),
                order_data.get('financial_status'),
                order_data.get('fulfillment_status')
            ))

    @staticmethod
    def insert_order_items(order_id: str, items: list):
        """Bulk insert line items for an order (replaces existing items)."""
        with get_db_connection() as conn:
            cursor = conn.cursor()

            # Delete existing items for this order
            cursor.execute("DELETE FROM shopify_order_items WHERE order_id = ?", (order_id,))

            # Insert new items
            for item in items:
                cursor.execute("""
                    INSERT INTO shopify_order_items (
                        order_id, product_id, variant_id,
                        product_title, variant_title,
                        quantity, price, total
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    order_id,
                    item.get('product_id'),
                    item.get('variant_id'),
                    item['product_title'],
                    item.get('variant_title'),
                    item['quantity'],
                    item['price'],
                    item['total']
                ))

    @staticmethod
    def get_orders(days: int = 30, status: str = None, limit: int = 100, offset: int = 0) -> list:
        """Get list of orders with optional filters."""
        with get_db_connection() as conn:
            cursor = conn.cursor()

            query = """
                SELECT
                    id, order_number, order_date, customer_email,
                    subtotal, total_price, shipping_charged, shipping_cost_estimated,
                    currency, financial_status, fulfillment_status
                FROM shopify_orders
                WHERE order_date >= date('now', 'localtime', '-' || ? || ' days')
            """
            params = [days]

            if status:
                query += " AND financial_status = ?"
                params.append(status)

            query += " ORDER BY order_date DESC, order_number DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])

            cursor.execute(query, params)
            rows = cursor.fetchall()

            return [
                {
                    'id': row[0],
                    'order_number': row[1],
                    'order_date': row[2],
                    'customer_email': row[3],
                    'subtotal': row[4],
                    'total_price': row[5],
                    'shipping_charged': row[6],
                    'shipping_cost_estimated': row[7],
                    'currency': row[8],
                    'financial_status': row[9],
                    'fulfillment_status': row[10]
                }
                for row in rows
            ]

    @staticmethod
    def get_order_detail(order_id: str) -> dict:
        """Get single order with all line items."""
        with get_db_connection() as conn:
            cursor = conn.cursor()

            # Get order
            cursor.execute("""
                SELECT
                    id, order_number, order_date, customer_email,
                    subtotal, total_price, shipping_charged, shipping_cost_estimated,
                    currency, financial_status, fulfillment_status
                FROM shopify_orders
                WHERE id = ?
            """, (order_id,))

            row = cursor.fetchone()
            if not row:
                return None

            order = {
                'id': row[0],
                'order_number': row[1],
                'order_date': row[2],
                'customer_email': row[3],
                'subtotal': row[4],
                'total_price': row[5],
                'shipping_charged': row[6],
                'shipping_cost_estimated': row[7],
                'currency': row[8],
                'financial_status': row[9],
                'fulfillment_status': row[10],
                'items': []
            }

            # Get line items
            cursor.execute("""
                SELECT
                    product_id, variant_id, product_title, variant_title,
                    quantity, price, total
                FROM shopify_order_items
                WHERE order_id = ?
            """, (order_id,))

            items = cursor.fetchall()
            order['items'] = [
                {
                    'product_id': item[0],
                    'variant_id': item[1],
                    'product_title': item[2],
                    'variant_title': item[3],
                    'quantity': item[4],
                    'price': item[5],
                    'total': item[6]
                }
                for item in items
            ]

            return order

    @staticmethod
    def upsert_shipping_profile(profile_data: dict):
        """Insert or update a shipping rule profile."""
        import uuid
        import json

        with get_db_connection() as conn:
            cursor = conn.cursor()

            # Generate UUID if not provided
            profile_id = profile_data.get('id', str(uuid.uuid4()))

            # If setting as default, unset other defaults
            if profile_data.get('is_default', False):
                cursor.execute("UPDATE shipping_profiles SET is_default = 0")

            cursor.execute("""
                INSERT INTO shipping_profiles (
                    id, name, description, priority, is_active, is_default,
                    match_conditions, cost_rules, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    description = excluded.description,
                    priority = excluded.priority,
                    is_active = excluded.is_active,
                    is_default = excluded.is_default,
                    match_conditions = excluded.match_conditions,
                    cost_rules = excluded.cost_rules,
                    updated_at = CURRENT_TIMESTAMP
            """, (
                profile_id,
                profile_data['name'],
                profile_data.get('description'),
                profile_data['priority'],
                profile_data.get('is_active', True),
                profile_data.get('is_default', False),
                json.dumps(profile_data['match_conditions']),
                json.dumps(profile_data['cost_rules'])
            ))

            return profile_id

    @staticmethod
    def get_shipping_profiles(active_only: bool = False) -> list:
        """Get all shipping profiles ordered by priority."""
        import json

        with get_db_connection() as conn:
            cursor = conn.cursor()

            query = "SELECT id, name, description, priority, is_active, is_default, match_conditions, cost_rules, created_at, updated_at FROM shipping_profiles"

            if active_only:
                query += " WHERE is_active = 1"

            query += " ORDER BY priority ASC, created_at ASC"

            cursor.execute(query)
            rows = cursor.fetchall()

            return [
                {
                    'id': row[0],
                    'name': row[1],
                    'description': row[2],
                    'priority': row[3],
                    'is_active': bool(row[4]),
                    'is_default': bool(row[5]),
                    'match_conditions': json.loads(row[6]),
                    'cost_rules': json.loads(row[7]),
                    'created_at': row[8],
                    'updated_at': row[9]
                }
                for row in rows
            ]

    @staticmethod
    def delete_shipping_profile(profile_id: str):
        """Delete a shipping profile."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM shipping_profiles WHERE id = ?", (profile_id,))

    @staticmethod
    def get_profile_usage_counts(days: int = None) -> dict:
        """Get the number of times each shipping profile has been applied to orders."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            if days is not None:
                cursor.execute("""
                    SELECT profile_id, COUNT(*) as usage_count
                    FROM order_shipping_calculations
                    WHERE profile_id IS NOT NULL
                      AND applied_at >= date('now', 'localtime', '-' || ? || ' days')
                    GROUP BY profile_id
                """, (days,))
            else:
                cursor.execute("""
                    SELECT profile_id, COUNT(*) as usage_count
                    FROM order_shipping_calculations
                    WHERE profile_id IS NOT NULL
                    GROUP BY profile_id
                """)
            return {row[0]: row[1] for row in cursor.fetchall()}

    @staticmethod
    def save_shipping_calculation(order_id: str, profile_id: str, calculated_cost: float, details: dict):
        """Save a shipping cost calculation result."""
        import json

        with get_db_connection() as conn:
            cursor = conn.cursor()

            # Save calculation record
            cursor.execute("""
                INSERT INTO order_shipping_calculations (
                    order_id, profile_id, calculated_cost, calculation_details
                )
                VALUES (?, ?, ?, ?)
            """, (
                order_id,
                profile_id,
                calculated_cost,
                json.dumps(details)
            ))

            # Update order with estimated cost
            cursor.execute("""
                UPDATE shopify_orders
                SET shipping_cost_estimated = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (calculated_cost, order_id))

    @staticmethod
    def get_shipping_calculations(order_id: str = None, days: int = 30) -> list:
        """Get shipping calculation history."""
        import json

        with get_db_connection() as conn:
            cursor = conn.cursor()

            query = """
                SELECT
                    c.id, c.order_id, c.profile_id, p.name as profile_name,
                    c.calculated_cost, c.calculation_details, c.applied_at
                FROM order_shipping_calculations c
                LEFT JOIN shipping_profiles p ON c.profile_id = p.id
                WHERE c.applied_at >= date('now', 'localtime', '-' || ? || ' days')
            """
            params = [days]

            if order_id:
                query += " AND c.order_id = ?"
                params.append(order_id)

            query += " ORDER BY c.applied_at DESC"

            cursor.execute(query, params)
            rows = cursor.fetchall()

            return [
                {
                    'id': row[0],
                    'order_id': row[1],
                    'profile_id': row[2],
                    'profile_name': row[3],
                    'calculated_cost': row[4],
                    'calculation_details': json.loads(row[5]) if row[5] else {},
                    'applied_at': row[6]
                }
                for row in rows
            ]

    @staticmethod
    def get_uncalculated_orders(limit: int = 100) -> list:
        """Get orders that don't have shipping cost estimates yet."""
        with get_db_connection() as conn:
            cursor = conn.cursor()

            cursor.execute("""
                SELECT id
                FROM shopify_orders
                WHERE shipping_cost_estimated IS NULL
                ORDER BY order_date DESC
                LIMIT ?
            """, (limit,))

            return [row['id'] for row in cursor.fetchall()]

    @staticmethod
    def bulk_upsert_orders(orders_data: list):
        """Bulk insert/update orders and their line items."""
        count = 0

        try:
            for order_data in orders_data:
                # Upsert order
                ShippingDatabase.upsert_order(order_data)

                # Insert line items if provided
                if 'items' in order_data:
                    ShippingDatabase.insert_order_items(order_data['id'], order_data['items'])

                count += 1

            return {
                'success': True,
                'orders_processed': count
            }

        except Exception as e:
            raise Exception(f"Failed to bulk upsert orders: {str(e)}")


class SettingsDatabase:
    """Database operations for application settings."""

    @staticmethod
    def set_setting(key: str, value: str, encrypted: bool = False):
        """Set or update a setting value (encryption parameter ignored - stored as plain text)."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO settings (key, value, encrypted, updated_at)
                VALUES (?, ?, 0, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    encrypted = 0,
                    updated_at = CURRENT_TIMESTAMP
            """, (key, value))

    @staticmethod
    def get_setting(key: str, default: str = None) -> Optional[str]:
        """Get a setting value (plain text, no decryption)."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT value
                FROM settings
                WHERE key = ?
            """, (key,))

            row = cursor.fetchone()
            if not row:
                return default

            return row['value']

    @staticmethod
    def delete_setting(key: str):
        """Delete a setting."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM settings WHERE key = ?", (key,))

    @staticmethod
    def get_all_settings() -> dict:
        """Get all settings (returns decrypted values)."""
        from cryptography.fernet import Fernet
        from app.config import settings as app_settings

        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT key, value, encrypted FROM settings")

            result = {}
            for row in cursor.fetchall():
                key = row['key']
                value = row['value']
                encrypted = row['encrypted']

                if encrypted and app_settings.encryption_key:
                    try:
                        cipher = Fernet(app_settings.encryption_key.encode())
                        value = cipher.decrypt(value.encode()).decode()
                    except Exception:
                        value = None

                result[key] = value

            return result


class ProductDatabase:
    """Database operations for Shopping product data."""

    @staticmethod
    def upsert_product(product_id: str, product_title: str, campaign_id: str, campaign_name: str = None,
                       ad_group_id: str = None, max_cpc: Optional[float] = None):
        """Insert or update a product-campaign combination.

        max_cpc is only overwritten when the script reports one, so a push
        without bids keeps the last known value.
        """
        if not campaign_id:
            raise ValueError("campaign_id is required")

        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO shopping_products (product_id, product_title, campaign_id, campaign_name, ad_group_id,
                                               max_cpc, max_cpc_updated_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, CASE WHEN ? IS NULL THEN NULL ELSE CURRENT_TIMESTAMP END, CURRENT_TIMESTAMP)
                ON CONFLICT(product_id, campaign_id) DO UPDATE SET
                    product_title = excluded.product_title,
                    campaign_name = excluded.campaign_name,
                    ad_group_id = excluded.ad_group_id,
                    max_cpc = COALESCE(excluded.max_cpc, shopping_products.max_cpc),
                    max_cpc_updated_at = COALESCE(excluded.max_cpc_updated_at, shopping_products.max_cpc_updated_at),
                    updated_at = CURRENT_TIMESTAMP
            """, (product_id, product_title, campaign_id, campaign_name, ad_group_id, max_cpc, max_cpc))

    @staticmethod
    def get_product(product_id: str, campaign_id: str) -> Optional[dict]:
        """Get one product-campaign row, or None."""
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT * FROM shopping_products WHERE product_id = ? AND campaign_id = ?",
                (product_id, campaign_id),
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def set_max_cpc(product_id: str, campaign_id: str, max_cpc: float):
        """Record a bid the script has just applied."""
        with get_db_connection() as conn:
            conn.execute("""
                UPDATE shopping_products
                SET max_cpc = ?, max_cpc_updated_at = CURRENT_TIMESTAMP
                WHERE product_id = ? AND campaign_id = ?
            """, (max_cpc, product_id, campaign_id))

    @staticmethod
    def upsert_product_metric(product_id: str, campaign_id: str, date_value: str, metric_name: str, value: float, unit: str):
        """Insert or update a product metric data point for a specific campaign."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO product_metrics (product_id, campaign_id, date, metric_name, value, unit)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id, campaign_id, date, metric_name) DO UPDATE SET
                    value = excluded.value,
                    unit = excluded.unit,
                    created_at = CURRENT_TIMESTAMP
            """, (product_id, campaign_id, date_value, metric_name, value, unit))

    @staticmethod
    def get_all_products(days: int = 30) -> List[dict]:
        """Get all products with their aggregated metrics."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT DISTINCT
                    p.product_id,
                    p.product_title,
                    p.campaign_id,
                    p.campaign_name,
                    p.ad_group_id,
                    p.max_cpc,
                    p.max_cpc_updated_at,
                    p.updated_at
                FROM shopping_products p
                ORDER BY p.product_title
            """)
            products = []
            for row in cursor.fetchall():
                product = dict(row)

                # Get aggregated metrics for this product-campaign combination
                product['metrics'] = ProductDatabase.get_aggregated_metrics(product['product_id'], product['campaign_id'], days)
                products.append(product)

            return products

    @staticmethod
    def get_aggregated_metrics(product_id: str, campaign_id: str, days: int = 30) -> List[dict]:
        """Get aggregated metrics for a product in a specific campaign over the last N days."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT
                    metric_name as name,
                    CASE
                        WHEN metric_name = 'ctr' THEN AVG(value)
                        ELSE SUM(value)
                    END as value,
                    unit
                FROM product_metrics
                WHERE product_id = ?
                    AND campaign_id = ?
                    AND date >= date('now', 'localtime', ? || ' days')
                GROUP BY metric_name, unit
                ORDER BY metric_name
            """, (product_id, campaign_id, -days))

            return [dict(row) for row in cursor.fetchall()]

    @staticmethod
    def get_product_time_series(product_id: str, campaign_id: str, metric_name: str, days: int = 30) -> dict:
        """Get time series data for a specific metric of a product in a specific campaign."""
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT
                    date,
                    value,
                    unit
                FROM product_metrics
                WHERE product_id = ?
                    AND campaign_id = ?
                    AND metric_name = ?
                    AND date >= date('now', 'localtime', ? || ' days')
                ORDER BY date ASC
            """, (product_id, campaign_id, metric_name, -days))

            data_points = [dict(row) for row in cursor.fetchall()]

            if not data_points:
                return {
                    "metric_name": metric_name,
                    "data_points": [],
                    "unit": ""
                }

            return {
                "metric_name": metric_name,
                "data_points": data_points,
                "unit": data_points[0]['unit'] if data_points else ""
            }

    @staticmethod
    def bulk_upsert_from_script(products_data: List[dict]) -> dict:
        """
        Bulk insert/update products and metrics from Google Ads Script data.

        Args:
            products_data: List of product dictionaries with structure:
                {
                    "product_id": "...",
                    "product_title": "...",
                    "metrics": [
                        {"date": "2024-01-01", "name": "clicks", "value": 10, "unit": "count"},
                        ...
                    ]
                }

        Returns:
            dict: Summary of operation with counts
        """
        products_processed = 0
        metrics_processed = 0

        with get_db_connection() as conn:
            for product in products_data:
                product_id = product['product_id']
                product_title = product['product_title']
                campaign_id = product.get('campaign_id')
                campaign_name = product.get('campaign_name')
                ad_group_id = product.get('ad_group_id')
                max_cpc = product.get('max_cpc')

                # Upsert product
                ProductDatabase.upsert_product(product_id, product_title, campaign_id, campaign_name, ad_group_id, max_cpc)
                products_processed += 1

                # Upsert metrics
                for metric in product.get('metrics', []):
                    # Convert average_cpc to cpc with proper unit conversion
                    metric_name = metric['name']
                    metric_value = float(metric['value'])
                    metric_unit = metric['unit']

                    if metric_name == 'average_cpc':
                        # Convert from micros (count) to USD
                        metric_name = 'cpc'
                        if metric_unit == 'count':  # Still in micros
                            metric_value = metric_value / 1000000
                            metric_unit = 'USD'

                    ProductDatabase.upsert_product_metric(
                        product_id=product_id,
                        campaign_id=campaign_id,
                        date_value=metric['date'],
                        metric_name=metric_name,
                        value=metric_value,
                        unit=metric_unit
                    )
                    metrics_processed += 1

        return {
            "products_processed": products_processed,
            "metrics_processed": metrics_processed
        }


ACTION_ORDER = {"include": 0, "set_bid": 1, "exclude": 2, "remove_node": 3}


def _change_row(row) -> dict:
    d = dict(row)
    if d.get("prior_state"):
        try:
            d["prior_state"] = json.loads(d["prior_state"])
        except (TypeError, ValueError):
            pass
    return d


class BidChangeDatabase:
    """
    Queue and audit log of catalog changes applied by the Google Ads script:
    max CPC bids (set_bid) and campaign membership (include / exclude / remove_node).
    Changes sharing a group_id (e.g. the two halves of a move) are cancelled,
    applied and reverted together.
    """

    FINAL_STATUSES = ("applied", "failed", "conflict")
    RESOLUTIONS = ("resolved", "superseded")

    @staticmethod
    def create(campaign_id: str, ad_group_id: str, product_id: str, old_max_cpc: Optional[float],
               new_max_cpc: Optional[float], reason: Optional[str], source: str = "claude",
               reverts_id: Optional[int] = None, action: str = "set_bid",
               prior_state: Optional[dict] = None, group_id: Optional[str] = None) -> dict:
        """
        Queue a change. Any older pending change for the same product in the same
        ad group is cancelled, along with the rest of its linked group.
        """
        if action not in ACTION_ORDER:
            raise ValueError(f"Invalid action: {action}")
        with get_db_connection() as conn:
            BidChangeDatabase._cancel_pending(
                conn, "product_id = ? AND ad_group_id = ?", (product_id, ad_group_id),
                "Superseded by a newer change", keep_group=group_id,
            )
            cursor = conn.execute("""
                INSERT INTO bid_changes (campaign_id, ad_group_id, product_id, action, old_max_cpc, new_max_cpc,
                                         prior_state, group_id, reason, source, reverts_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (campaign_id, ad_group_id, product_id, action, old_max_cpc, new_max_cpc,
                  json.dumps(prior_state) if prior_state is not None else None,
                  group_id, reason, source, reverts_id))
            row = conn.execute("SELECT * FROM bid_changes WHERE id = ?", (cursor.lastrowid,)).fetchone()
            return _change_row(row)

    @staticmethod
    def _cancel_pending(conn, where: str, params: tuple, error: str, keep_group: Optional[str] = None) -> int:
        """Cancel matching pending changes and every pending change linked to them."""
        rows = conn.execute(f"SELECT id, group_id FROM bid_changes WHERE status = 'pending' AND {where}",
                            params).fetchall()
        ids = {r["id"] for r in rows}
        groups = {r["group_id"] for r in rows if r["group_id"] and r["group_id"] != keep_group}
        for g in groups:
            ids.update(r["id"] for r in conn.execute(
                "SELECT id FROM bid_changes WHERE status = 'pending' AND group_id = ?", (g,)))
        for change_id in ids:
            conn.execute("UPDATE bid_changes SET status = 'cancelled', error = ? WHERE id = ?", (error, change_id))
        return len(ids)

    @staticmethod
    def get(change_id: int) -> Optional[dict]:
        with get_db_connection() as conn:
            row = conn.execute("SELECT * FROM bid_changes WHERE id = ?", (change_id,)).fetchone()
            return _change_row(row) if row else None

    @staticmethod
    def get_group(group_id: str) -> List[dict]:
        with get_db_connection() as conn:
            rows = conn.execute("SELECT * FROM bid_changes WHERE group_id = ? ORDER BY id", (group_id,)).fetchall()
            return [_change_row(r) for r in rows]

    @staticmethod
    def list(status: Optional[str] = None, limit: int = 50, action: Optional[str] = None,
             include_resolved: bool = True) -> List[dict]:
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if action:
            clauses.append("action = ?")
            params.append(action)
        if not include_resolved:
            clauses.append("resolution IS NULL")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with get_db_connection() as conn:
            rows = conn.execute(f"SELECT * FROM bid_changes {where} ORDER BY id DESC LIMIT ?",
                                (*params, limit)).fetchall()
            return [_change_row(r) for r in rows]

    @staticmethod
    def pending() -> List[dict]:
        """Pending changes in apply order: includes first, then bids, excludes, removals."""
        with get_db_connection() as conn:
            rows = conn.execute("SELECT * FROM bid_changes WHERE status = 'pending'").fetchall()
        changes = [_change_row(r) for r in rows]
        changes.sort(key=lambda c: (ACTION_ORDER.get(c["action"], 9), c["id"]))
        return changes

    @staticmethod
    def cancel(change_id: int) -> List[int]:
        """Cancel a pending change and the rest of its linked group. Returns the cancelled IDs."""
        with get_db_connection() as conn:
            row = conn.execute("SELECT group_id FROM bid_changes WHERE id = ? AND status = 'pending'",
                               (change_id,)).fetchone()
            if not row:
                return []
            if row["group_id"]:
                ids = [r["id"] for r in conn.execute(
                    "SELECT id FROM bid_changes WHERE status = 'pending' AND group_id = ?", (row["group_id"],))]
            else:
                ids = [change_id]
            for i in ids:
                conn.execute("UPDATE bid_changes SET status = 'cancelled' WHERE id = ?", (i,))
            return ids

    @staticmethod
    def record_result(change_id: int, status: str, applied_max_cpc: Optional[float] = None,
                      error: Optional[str] = None) -> Optional[dict]:
        """Record the script's outcome for a pending change. Ignores changes that are no longer pending."""
        if status not in BidChangeDatabase.FINAL_STATUSES:
            raise ValueError(f"Invalid status: {status}")
        with get_db_connection() as conn:
            row = conn.execute("SELECT * FROM bid_changes WHERE id = ?", (change_id,)).fetchone()
            if not row or row["status"] != "pending":
                return None
            conn.execute("""
                UPDATE bid_changes
                SET status = ?, error = ?, applied_at = CASE WHEN ? = 'applied' THEN CURRENT_TIMESTAMP END
                WHERE id = ?
            """, (status, error, status, change_id))
            if status == "applied":
                # Older failures for the same target and kind no longer need attention
                is_bid = row["action"] == "set_bid"
                conn.execute(f"""
                    UPDATE bid_changes
                    SET resolution = 'superseded', resolution_note = ?, resolved_at = CURRENT_TIMESTAMP
                    WHERE product_id = ? AND ad_group_id = ? AND id < ?
                      AND status IN ('failed', 'conflict') AND resolution IS NULL
                      AND action {"=" if is_bid else "!="} 'set_bid'
                """, (f"Later change #{change_id} applied", row["product_id"], row["ad_group_id"], change_id))

        if status == "applied":
            action = row["action"]
            bid = applied_max_cpc if applied_max_cpc is not None else row["new_max_cpc"]
            if action == "set_bid":
                ProductDatabase.set_max_cpc(row["product_id"], row["campaign_id"], bid)
                MembershipDatabase.update_item(row["ad_group_id"], row["product_id"], row["campaign_id"],
                                               "biddable", bid)
            elif action == "include":
                MembershipDatabase.update_item(row["ad_group_id"], row["product_id"], row["campaign_id"],
                                               "biddable", bid)
            elif action == "exclude":
                MembershipDatabase.update_item(row["ad_group_id"], row["product_id"], row["campaign_id"],
                                               "excluded", None)
            elif action == "remove_node":
                MembershipDatabase.remove_item(row["ad_group_id"], row["product_id"])
        return BidChangeDatabase.get(change_id)

    @staticmethod
    def resolve(change_ids: Optional[List[int]], statuses: List[str], older_than_days: Optional[int],
                resolution: str, note: Optional[str]) -> List[int]:
        """Mark failed/conflict changes as resolved or superseded. Returns the affected IDs."""
        if resolution not in BidChangeDatabase.RESOLUTIONS:
            raise ValueError(f"resolution must be one of {BidChangeDatabase.RESOLUTIONS}")
        statuses = [s for s in statuses if s in ("failed", "conflict")] or ["failed"]
        clauses = [f"status IN ({','.join('?' * len(statuses))})", "resolution IS NULL"]
        params: list = list(statuses)
        if change_ids:
            clauses.append(f"id IN ({','.join('?' * len(change_ids))})")
            params.extend(change_ids)
        if older_than_days is not None:
            clauses.append("created_at <= datetime('now', ?)")
            params.append(f"-{int(older_than_days)} days")
        where = " AND ".join(clauses)
        with get_db_connection() as conn:
            ids = [r["id"] for r in conn.execute(f"SELECT id FROM bid_changes WHERE {where}", params)]
            for i in ids:
                conn.execute("""
                    UPDATE bid_changes SET resolution = ?, resolution_note = ?, resolved_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                """, (resolution, note, i))
        return ids


class MembershipDatabase:
    """
    What Google Ads currently has: Shopping ad groups and the item-ID product
    groups in each (biddable or excluded). Replaced by every script snapshot.
    """

    @staticmethod
    def replace_snapshot(ad_groups: List[dict], items: List[dict]) -> dict:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        campaign_of = {str(a["ad_group_id"]): str(a["campaign_id"]) for a in ad_groups}
        with get_db_connection() as conn:
            conn.execute("DELETE FROM shopping_ad_groups")
            conn.execute("DELETE FROM campaign_membership")
            for a in ad_groups:
                conn.execute("""
                    INSERT OR REPLACE INTO shopping_ad_groups (ad_group_id, ad_group_name, ad_group_status,
                        campaign_id, campaign_name, campaign_status, snapshot_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (str(a["ad_group_id"]), a.get("ad_group_name"), a.get("ad_group_status"),
                      str(a["campaign_id"]), a.get("campaign_name"), a.get("campaign_status"), now))
            stored = 0
            for item in items:
                ad_group_id = str(item["ad_group_id"])
                if ad_group_id not in campaign_of:
                    continue
                conn.execute("""
                    INSERT OR REPLACE INTO campaign_membership (ad_group_id, product_id, campaign_id, state,
                        max_cpc, snapshot_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (ad_group_id, str(item["product_id"]).lower(), campaign_of[ad_group_id], item["state"],
                      item.get("max_cpc") if item["state"] == "biddable" else None, now))
                stored += 1
        return {"ad_groups": len(ad_groups), "items": stored, "snapshot_at": now}

    @staticmethod
    def snapshot_at() -> Optional[str]:
        with get_db_connection() as conn:
            row = conn.execute("SELECT MAX(snapshot_at) FROM shopping_ad_groups").fetchone()
            return row[0] if row else None

    @staticmethod
    def ad_groups(campaign_id: Optional[str] = None) -> List[dict]:
        with get_db_connection() as conn:
            if campaign_id:
                rows = conn.execute("SELECT * FROM shopping_ad_groups WHERE campaign_id = ? ORDER BY ad_group_id",
                                    (campaign_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM shopping_ad_groups ORDER BY campaign_name, ad_group_id").fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def get_ad_group(ad_group_id: str) -> Optional[dict]:
        with get_db_connection() as conn:
            row = conn.execute("SELECT * FROM shopping_ad_groups WHERE ad_group_id = ?", (ad_group_id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def get_item(ad_group_id: str, product_id: str) -> Optional[dict]:
        with get_db_connection() as conn:
            row = conn.execute("SELECT * FROM campaign_membership WHERE ad_group_id = ? AND product_id = ?",
                               (ad_group_id, product_id.lower())).fetchone()
            return dict(row) if row else None

    @staticmethod
    def items(campaign_id: Optional[str] = None, product_id: Optional[str] = None) -> List[dict]:
        clauses, params = [], []
        if campaign_id:
            clauses.append("m.campaign_id = ?")
            params.append(campaign_id)
        if product_id:
            clauses.append("m.product_id = ?")
            params.append(product_id.lower())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with get_db_connection() as conn:
            rows = conn.execute(f"""
                SELECT m.*, g.campaign_name, g.campaign_status, g.ad_group_status
                FROM campaign_membership m LEFT JOIN shopping_ad_groups g ON g.ad_group_id = m.ad_group_id
                {where} ORDER BY g.campaign_name, m.product_id
            """, params).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def update_item(ad_group_id: str, product_id: str, campaign_id: str, state: str, max_cpc: Optional[float]):
        with get_db_connection() as conn:
            conn.execute("""
                INSERT INTO campaign_membership (ad_group_id, product_id, campaign_id, state, max_cpc, snapshot_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(ad_group_id, product_id) DO UPDATE SET state = excluded.state, max_cpc = excluded.max_cpc
            """, (ad_group_id, product_id.lower(), campaign_id, state, max_cpc,
                  datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")))

    @staticmethod
    def remove_item(ad_group_id: str, product_id: str):
        with get_db_connection() as conn:
            conn.execute("DELETE FROM campaign_membership WHERE ad_group_id = ? AND product_id = ?",
                         (ad_group_id, product_id.lower()))


# Initialize database on module import
init_database()
