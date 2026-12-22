/**
 * Google Ads Script to export campaign data to Marketing Tracker API
 *
 * ⚠️  IMPORTANT: DO NOT MODIFY THIS SCRIPT MANUALLY ⚠️
 *
 * This script is FULLY CONFIG-DRIVEN. All settings (metrics to fetch, date ranges,
 * filters, parsing rules) are controlled by the API endpoint /api/script-config.
 *
 * To add new metrics or change behavior:
 * 1. Update backend/app/routers/script_config.py
 * 2. Add metric to the "metrics" array
 * 3. If it needs special parsing (micros conversion, renaming, etc.), add it to "metric_metadata"
 * 4. The script will automatically handle it at runtime - NO SCRIPT CHANGES NEEDED
 *
 * Example - Adding a new metric with custom parsing:
 * In script_config.py, add to metric_metadata:
 * "new_metric_name": {
 *   "conversion": "micros_to_usd",  // or "percentage" or omit for raw value
 *   "display_name": "custom_name",  // how to store it in the database
 *   "unit": "USD"  // or "%" or "count"
 * }
 *
 * SETUP INSTRUCTIONS:
 * 1. Go to your Google Ads account: https://ads.google.com
 * 2. Click Tools & Settings → Bulk Actions → Scripts
 * 3. Click the "+" button to create a new script
 * 4. Paste this entire code
 * 5. Update the API_BASE_URL constant below with your domain
 * 6. Optional: Set API_KEY if you want authentication
 * 7. Click "Preview" to test, then "Save"
 * 8. Schedule to run every hour or daily
 *
 * The script fetches its configuration from your server at runtime,
 * so you can change settings without updating the script.
 *
 * This script will:
 * - Fetch all active campaigns and shopping products
 * - Get metrics for the configured date range
 * - Push data to your API endpoint
 * - No Google Ads API developer token needed!
 */

// ========== CONFIGURATION ==========
// Update this to your deployed domain
const API_BASE_URL = 'https://marketing.brianborncamp.com';

// Optional: Set an API key for basic authentication
const API_KEY = '';  // REQUIRED: paste SYNC_API_KEY from the server's .env

// true = only log planned bid/membership changes; nothing is written or reported
const DRY_RUN = false;

// ====================================
// Runtime config (fetched from server)
let CONFIG = null;


/**
 * Fetch runtime configuration from the server
 */
function fetchConfig() {
  try {
    const url = API_BASE_URL + '/api/script-config';
    const response = UrlFetchApp.fetch(url, {
      method: 'GET',
      muteHttpExceptions: true
    });

    if (response.getResponseCode() === 200) {
      CONFIG = JSON.parse(response.getContentText());
      Logger.log('✓ Loaded config version: ' + CONFIG.version);
      Logger.log('  Days of history: ' + CONFIG.days_of_history);
      Logger.log('  Campaign status filter: ' + CONFIG.campaign_filters.status);
      Logger.log('  Require impressions: ' + CONFIG.campaign_filters.require_impressions);
      return true;
    } else {
      Logger.log('⚠ Could not fetch config from server, using defaults');
      // Fallback defaults
      CONFIG = {
        days_of_history: 30,
        product_days_of_history: 7,
        campaign_filters: { status: 'ENABLED', require_impressions: true },
        metrics: ['cost_micros', 'clicks', 'impressions', 'ctr', 'conversions', 'conversions_value'],
        query_settings: { include_today: true },
        endpoints: { push_campaigns: '/api/sync/push', push_products: '/api/sync/push-products' }
      };
      return false;
    }
  } catch (e) {
    Logger.log('⚠ Error fetching config: ' + e.message + ', using defaults');
    CONFIG = {
      days_of_history: 30,
      product_days_of_history: 7,
      campaign_filters: { status: 'ENABLED', require_impressions: true },
      metrics: ['cost_micros', 'clicks', 'impressions', 'ctr', 'conversions', 'conversions_value'],
      query_settings: { include_today: true },
      endpoints: { push_campaigns: '/api/sync/push', push_products: '/api/sync/push-products' }
    };
    return false;
  }
}


/**
 * Main function - this is called when the script runs
 */
function main() {
  Logger.log('========================================');
  Logger.log('Marketing Tracker Sync Script Starting');
  Logger.log('========================================');

  try {
    // Fetch configuration from server
    fetchConfig();

    // Apply bid and campaign membership changes queued from Claude, then
    // report current membership, before pulling fresh stats.
    try {
      applyCatalogChanges();
    } catch (changeError) {
      Logger.log('✗ Catalog changes skipped - ' + changeError.message);
    }
    try {
      pushMembershipSnapshot();
    } catch (snapshotError) {
      Logger.log('✗ Membership snapshot skipped - ' + snapshotError.message);
    }

    // Fetch campaign data
    const campaignData = fetchCampaignData();

    Logger.log('Fetched ' + campaignData.campaigns.length + ' campaigns');

    // Push to API
    const result = pushToAPI(campaignData);

    Logger.log('✓ Sync completed successfully');
    Logger.log('Campaigns processed: ' + result.campaigns_processed);
    Logger.log('Metrics processed: ' + result.metrics_processed);

    // Fetch and push Shopping product data
    try {
      const productData = fetchShoppingProductData();

      if (productData.products.length > 0) {
        Logger.log('Fetched ' + productData.products.length + ' Shopping products');
        const productResult = pushProductDataToAPI(productData);
        Logger.log('✓ Product sync completed');
        Logger.log('Products processed: ' + productResult.products_processed);
      } else {
        Logger.log('No Shopping campaign data available');
      }
    } catch (productError) {
      Logger.log('Note: Product data sync skipped - ' + productError.message);
    }

  } catch (error) {
    Logger.log('✗ ERROR: ' + error.message);
    Logger.log(error.stack);
  }
}


/**
 * Fetch campaign data with metrics from Google Ads
 */
function fetchCampaignData() {
  const campaigns = {};
  const dateRange = getDateRange(CONFIG.days_of_history);

  Logger.log('Fetching campaign list and metrics...');

  // Build metrics list dynamically from CONFIG
  const metricsToFetch = CONFIG.metrics || ['cost_micros', 'clicks', 'impressions', 'ctr', 'conversions'];
  const metricsFields = metricsToFetch.map(m => 'metrics.' + m).join(',\n      ');

  // First query: Get all campaigns with historical data
  const historicalQuery = `
    SELECT
      campaign.id,
      campaign.name,
      campaign.status,
      segments.date,
      ${metricsFields}
    FROM campaign
    WHERE campaign.status != REMOVED
      AND segments.date DURING ${dateRange}
    ORDER BY campaign.id, segments.date ASC
  `;

  const report = AdsApp.report(historicalQuery);
  const rows = report.rows();

  while (rows.hasNext()) {
    const row = rows.next();
    const campaignId = row['campaign.id'];
    const campaignName = row['campaign.name'];
    const campaignStatus = row['campaign.status'];
    const date = row['segments.date'];

    // Initialize campaign if not exists
    if (!campaigns[campaignId]) {
      campaigns[campaignId] = {
        id: campaignId,
        name: campaignName,
        status: campaignStatus,
        platform: 'google_ads',
        metrics: []
      };
      Logger.log('  - ' + campaignName + ' (' + campaignStatus + ')');
    }

    // Parse metrics dynamically
    parseAndAddMetrics(row, date, campaigns[campaignId].metrics);
  }

  // Second query: Get TODAY's data for real-time updates
  if (CONFIG.query_settings && CONFIG.query_settings.include_today) {
    try {
      const todayQuery = `
        SELECT
          campaign.id,
          campaign.name,
          campaign.status,
          segments.date,
          ${metricsFields}
        FROM campaign
        WHERE campaign.status != REMOVED
          AND segments.date DURING TODAY
        ORDER BY campaign.id, segments.date ASC
      `;

      const todayReport = AdsApp.report(todayQuery);
      const todayRows = todayReport.rows();

      while (todayRows.hasNext()) {
        const row = todayRows.next();
        const campaignId = row['campaign.id'];
        const campaignName = row['campaign.name'];
        const campaignStatus = row['campaign.status'];
        const date = row['segments.date'];

        // Initialize campaign if not exists (in case it's a new campaign today)
        if (!campaigns[campaignId]) {
          campaigns[campaignId] = {
            id: campaignId,
            name: campaignName,
            status: campaignStatus,
            platform: 'google_ads',
            metrics: []
          };
        }

        // Parse metrics dynamically
        parseAndAddMetrics(row, date, campaigns[campaignId].metrics);
      }

      Logger.log('✓ Included today\'s real-time data');
    } catch (e) {
      Logger.log('Note: No data available for today yet');
    }
  }

  // Convert to array
  const campaignArray = Object.values(campaigns);
  Logger.log('Total campaigns processed: ' + campaignArray.length);

  return {
    campaigns: campaignArray,
    source: 'google_ads_script'
  };
}


/**
 * Parse metrics from a row and add to metrics array
 * Dynamically handles metrics based on CONFIG.metrics
 *
 * ⚠️  DO NOT ADD HARDCODED METRIC HANDLERS HERE ⚠️
 *
 * This function is designed to be config-driven:
 * 1. First checks CONFIG.metric_metadata for custom parsing rules
 * 2. Falls back to pattern-based handlers for backwards compatibility
 * 3. Uses sensible defaults for unknown metrics
 *
 * To handle a new metric properly:
 * - Add it to backend/app/routers/script_config.py in the metric_metadata object
 * - The function will automatically apply the conversion/naming from config
 * - NO CHANGES TO THIS FUNCTION ARE NEEDED
 */
function parseAndAddMetrics(row, date, metricsArray) {
  const metricsConfig = CONFIG.metrics || ['cost_micros', 'clicks', 'impressions', 'ctr', 'conversions'];
  const metricMetadata = CONFIG.metric_metadata || {};

  metricsConfig.forEach(function(metricName) {
    const fieldName = 'metrics.' + metricName;
    const rawValue = row[fieldName];

    if (rawValue === undefined || rawValue === null) {
      return;  // Skip if metric not available
    }

    // Parse value and determine name/unit
    let value, name, unit;

    // Check if there's metadata for this metric
    if (metricMetadata[metricName]) {
      const metadata = metricMetadata[metricName];

      // Apply conversion based on metadata
      if (metadata.conversion === 'micros_to_usd') {
        value = parseInt(rawValue) / 1000000;
      } else if (metadata.conversion === 'percentage') {
        value = parseFloat(rawValue) * 100;
      } else {
        value = parseFloat(rawValue) || parseInt(rawValue) || 0;
      }

      name = metadata.display_name || metricName;
      unit = metadata.unit || 'count';
    }
    // Hardcoded handlers for backwards compatibility
    else if (metricName === 'cost_micros') {
      value = parseInt(rawValue) / 1000000;
      name = 'spend';
      unit = 'USD';
    } else if (metricName === 'ctr') {
      value = parseFloat(rawValue) * 100;
      name = 'ctr';
      unit = '%';
    } else if (metricName === 'conversions_value') {
      value = parseFloat(rawValue);
      name = 'conversion_value';
      unit = 'USD';
    }
    // Pattern-based handlers
    else if (metricName.includes('micros')) {
      value = parseInt(rawValue) / 1000000;
      name = metricName.replace('_micros', '');
      unit = 'USD';
    } else if (metricName.includes('rate') || metricName.includes('ctr')) {
      value = parseFloat(rawValue) * 100;
      name = metricName;
      unit = '%';
    } else {
      value = parseFloat(rawValue) || parseInt(rawValue) || 0;
      name = metricName;
      unit = 'count';
    }

    metricsArray.push({
      date: date,
      name: name,
      value: value,
      unit: unit
    });
  });
}


/**
 * Fetch Shopping product performance data
 */
function fetchShoppingProductData() {
  const products = {};
  const productDays = CONFIG.product_days_of_history || CONFIG.days_of_history;
  const dateRange = getDateRange(productDays);

  Logger.log('Fetching Shopping product performance data (last ' + productDays + ' days)...');

  // Step 1: Get currently enabled product item IDs from product groups
  Logger.log('Step 1: Finding currently enabled product item IDs in ad groups...');
  const enabledProducts = {};  // Map of campaign_id|product_id -> true

  const productGroupQuery = `
    SELECT
      campaign.id,
      ad_group.id,
      ad_group_criterion.listing_group.case_value.product_item_id.value,
      ad_group_criterion.status,
      ad_group_criterion.cpc_bid_micros,
      ad_group_criterion.effective_cpc_bid_micros
    FROM ad_group_criterion
    WHERE campaign.status = 'ENABLED'
      AND ad_group.status = 'ENABLED'
      AND ad_group_criterion.type = 'LISTING_GROUP'
      AND ad_group_criterion.status = 'ENABLED'
      AND ad_group_criterion.listing_group.type = 'UNIT'
  `;

  try {
    const pgReport = AdsApp.report(productGroupQuery);
    const pgRows = pgReport.rows();

    let rowCount = 0;
    let nullCount = 0;

    while (pgRows.hasNext()) {
      const row = pgRows.next();
      rowCount++;
      const campaignId = row['campaign.id'];
      const adGroupId = row['ad_group.id'];
      const productItemId = row['ad_group_criterion.listing_group.case_value.product_item_id.value'];

      if (productItemId && productItemId.trim() !== '') {
        const key = campaignId + '|' + productItemId;
        enabledProducts[key] = {
          enabled: true,
          adGroupId: adGroupId,
          maxCpc: microsToUsd(row['ad_group_criterion.effective_cpc_bid_micros'] || row['ad_group_criterion.cpc_bid_micros'])
        };
      } else {
        nullCount++;
      }
    }

    Logger.log('Product group query returned ' + rowCount + ' rows (' + nullCount + ' with null product_item_id)');
    Logger.log('Found ' + Object.keys(enabledProducts).length + ' unique enabled product item IDs');

    if (Object.keys(enabledProducts).length === 0) {
      Logger.log('WARNING: No enabled products found! Falling back to include all products.');
    }
  } catch (e) {
    Logger.log('ERROR fetching product groups: ' + e.message);
    Logger.log('Stack: ' + e.stack);
    Logger.log('Falling back to performance-only data (all products will be included)');
  }

  // Step 2: Get performance data for the date range
  Logger.log('Step 2: Fetching performance metrics...');

  // Build metrics list dynamically from CONFIG
  const metricsToFetch = CONFIG.metrics || ['cost_micros', 'clicks', 'impressions', 'ctr', 'conversions', 'conversions_value'];
  const metricsFields = metricsToFetch.map(m => 'metrics.' + m).join(',\n      ');

  const performanceQuery = `
    SELECT
      campaign.id,
      campaign.name,
      campaign.status,
      segments.product_item_id,
      segments.product_title,
      segments.date,
      ${metricsFields}
    FROM shopping_performance_view
    WHERE campaign.status = 'ENABLED'
      AND segments.date DURING ${dateRange}
    ORDER BY segments.product_item_id, segments.date ASC
  `;

  const report = AdsApp.report(performanceQuery);
  const rows = report.rows();

  while (rows.hasNext()) {
    const row = rows.next();
    const campaignId = row['campaign.id'];
    const campaignName = row['campaign.name'];
    const productId = row['segments.product_item_id'];
    const productTitle = row['segments.product_title'];
    const date = row['segments.date'];

    // Create unique key for product-campaign combination
    const productCampaignKey = campaignId + '|' + productId;

    // FILTER: Only include if this product is currently enabled in the campaign's product groups
    if (Object.keys(enabledProducts).length > 0 && !enabledProducts[productCampaignKey]) {
      continue;  // Skip products that are not currently enabled
    }

    // Initialize product-campaign combination if not exists
    if (!products[productCampaignKey]) {
      const adGroupId = enabledProducts[productCampaignKey] ? enabledProducts[productCampaignKey].adGroupId : null;
      products[productCampaignKey] = {
        product_id: productId,
        product_title: productTitle,
        campaign_id: campaignId,
        campaign_name: campaignName,
        ad_group_id: adGroupId,
        max_cpc: enabledProducts[productCampaignKey] ? enabledProducts[productCampaignKey].maxCpc : null,
        metrics: []
      };
    }

    // Parse metrics dynamically
    parseAndAddMetrics(row, date, products[productCampaignKey].metrics);
  }

  // Query TODAY's data for real-time updates
  if (CONFIG.query_settings && CONFIG.query_settings.include_today) {
    try {
      Logger.log('Step 3: Fetching today\'s data...');

      const todayQuery = `
        SELECT
          campaign.id,
          campaign.name,
          campaign.status,
          segments.product_item_id,
          segments.product_title,
          segments.date,
          ${metricsFields}
        FROM shopping_performance_view
        WHERE campaign.status = 'ENABLED'
          AND segments.date DURING TODAY
        ORDER BY segments.product_item_id, segments.date ASC
      `;

      const todayReport = AdsApp.report(todayQuery);
      const todayRows = todayReport.rows();

      while (todayRows.hasNext()) {
        const row = todayRows.next();
        const campaignId = row['campaign.id'];
        const campaignName = row['campaign.name'];
        const productId = row['segments.product_item_id'];
        const productTitle = row['segments.product_title'];
        const date = row['segments.date'];

        // Create unique key for product-campaign combination
        const productCampaignKey = campaignId + '|' + productId;

        // FILTER: Only include if this product is currently enabled in the campaign's product groups
        if (Object.keys(enabledProducts).length > 0 && !enabledProducts[productCampaignKey]) {
          continue;  // Skip products that are not currently enabled
        }

        // Initialize product-campaign combination if not exists
        if (!products[productCampaignKey]) {
          const adGroupId = enabledProducts[productCampaignKey] ? enabledProducts[productCampaignKey].adGroupId : null;
          products[productCampaignKey] = {
            product_id: productId,
            product_title: productTitle,
            campaign_id: campaignId,
            campaign_name: campaignName,
            ad_group_id: adGroupId,
            max_cpc: enabledProducts[productCampaignKey] ? enabledProducts[productCampaignKey].maxCpc : null,
            metrics: []
          };
        }

        // Parse metrics dynamically
        parseAndAddMetrics(row, date, products[productCampaignKey].metrics);
      }

      Logger.log('✓ Included today\'s product data');
    } catch (e) {
      Logger.log('Note: No product data available for today yet');
    }
  }

  const productArray = Object.values(products);
  Logger.log('Total products processed: ' + productArray.length);

  return {
    products: productArray,
    source: 'google_ads_script'
  };
}


/**
 * Get date range string for GAQL query
 */
function getDateRange(days) {
  if (days === 7) return 'LAST_7_DAYS';
  if (days === 14) return 'LAST_14_DAYS';
  if (days === 30) return 'LAST_30_DAYS';

  // Custom date range
  const today = new Date();
  const startDate = new Date(today);
  startDate.setDate(startDate.getDate() - days);

  const formatDate = (date) => {
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, '0');
    const day = String(date.getDate()).padStart(2, '0');
    return `${year}${month}${day}`;
  };

  return formatDate(startDate) + ',' + formatDate(today);
}


/**
 * Push data to the API endpoint
 */
function pushToAPI(data) {
  const url = API_BASE_URL + CONFIG.endpoints.push_campaigns;

  const headers = {
    'Content-Type': 'application/json'
  };

  // Add API key if configured
  if (API_KEY && API_KEY.length > 0) {
    headers['X-API-Key'] = API_KEY;
  }

  const options = {
    method: 'post',
    headers: headers,
    payload: JSON.stringify(data),
    muteHttpExceptions: true
  };

  Logger.log('Pushing data to API: ' + url);

  const response = UrlFetchApp.fetch(url, options);
  const responseCode = response.getResponseCode();
  const responseBody = response.getContentText();

  Logger.log('API Response Code: ' + responseCode);

  if (responseCode !== 200) {
    throw new Error('API returned error: ' + responseCode + ' - ' + responseBody);
  }

  const result = JSON.parse(responseBody);

  if (!result.success) {
    throw new Error('API indicated failure: ' + responseBody);
  }

  return result;
}


/**
 * Push product data to the API endpoint
 */
function pushProductDataToAPI(data) {
  // Use the products endpoint from config
  const url = API_BASE_URL + CONFIG.endpoints.push_products;

  const headers = {
    'Content-Type': 'application/json'
  };

  // Add API key if configured
  if (API_KEY && API_KEY.length > 0) {
    headers['X-API-Key'] = API_KEY;
  }

  const options = {
    method: 'post',
    headers: headers,
    payload: JSON.stringify(data),
    muteHttpExceptions: true
  };

  Logger.log('Pushing product data to API: ' + url);

  const response = UrlFetchApp.fetch(url, options);
  const responseCode = response.getResponseCode();
  const responseBody = response.getContentText();

  Logger.log('API Response Code: ' + responseCode);

  if (responseCode !== 200) {
    throw new Error('API returned error: ' + responseCode + ' - ' + responseBody);
  }

  const result = JSON.parse(responseBody);

  if (!result.success) {
    throw new Error('API indicated failure: ' + responseBody);
  }

  return result;
}


// ========== CATALOG CHANGES (bids + campaign membership) ==========

function microsToUsd(micros) {
  if (micros === null || micros === undefined || micros === '') return null;
  const n = parseInt(micros, 10);
  return isNaN(n) || n <= 0 ? null : n / 1000000;
}

function apiRequest(method, path, body) {
  const headers = { 'Content-Type': 'application/json' };
  if (API_KEY && API_KEY.length > 0) {
    headers['X-API-Key'] = API_KEY;
  }
  const options = { method: method, headers: headers, muteHttpExceptions: true };
  if (body !== undefined) {
    options.payload = JSON.stringify(body);
  }
  const response = UrlFetchApp.fetch(API_BASE_URL + path, options);
  const code = response.getResponseCode();
  if (code !== 200) {
    throw new Error(method.toUpperCase() + ' ' + path + ' returned ' + code + ': ' + response.getContentText());
  }
  return JSON.parse(response.getContentText());
}

function iteratorToArray(it) {
  const out = [];
  while (it.hasNext()) out.push(it.next());
  return out;
}

function isItemNode(pg) {
  return String(pg.getDimension()).toUpperCase() === 'ITEM_ID';
}

/**
 * Load an ad group's product group tree and find the one node whose children
 * are item-ID product groups. New items are only ever added next to existing
 * item-ID siblings; an ad group that isn't already split by item ID is left alone.
 */
function loadItemTree(adGroupId) {
  const adGroups = AdsApp.shoppingAdGroups().withIds([Number(adGroupId)]).get();
  if (!adGroups.hasNext()) {
    return { error: 'ad group not found' };
  }
  const root = adGroups.next().rootProductGroup();
  const parents = [];
  const queue = [root];
  while (queue.length > 0) {
    const node = queue.shift();
    const kids = iteratorToArray(node.children().get());
    if (kids.some(isItemNode)) {
      parents.push({ node: node, kids: kids });
    }
    kids.forEach(function (k) {
      if (!isItemNode(k)) queue.push(k);
    });
  }
  if (parents.length === 0) {
    return { error: 'ad group is not subdivided by item ID; set that up once in Google Ads' };
  }
  if (parents.length > 1) {
    return { error: 'unsupported tree: item IDs are split under ' + parents.length + ' different product groups' };
  }
  const items = {};
  parents[0].kids.forEach(function (k) {
    if (isItemNode(k) && !k.isOtherCase() && k.getValue()) {
      items[String(k.getValue()).toLowerCase()] = k;
    }
  });
  return { parent: parents[0].node, items: items };
}

/**
 * Fetch queued changes (bids, includes, excludes, removals), apply them to the
 * product group trees, and report results.
 *
 * Safety:
 * - Only the target item's own product group is touched; "Everything else" and
 *   sibling items are never re-bid or excluded.
 * - The server sends includes first. If the include of a linked move fails, the
 *   matching exclude is skipped, so the product is never dark.
 * - Bids are re-checked against the server's limits. A bid change whose live bid
 *   no longer matches the queued one is reported as a conflict.
 * - In DRY_RUN or Preview mode the planned operations are only logged.
 */
function applyCatalogChanges() {
  const pending = apiRequest('get', '/api/bid-changes/pending?all_actions=true');
  const changes = pending.changes || [];
  const limits = pending.limits || {};
  if (changes.length === 0) {
    Logger.log('No queued catalog changes.');
    return;
  }

  const noWrite = DRY_RUN || AdsApp.getExecutionInfo().isPreview();
  Logger.log('Processing ' + changes.length + ' queued change(s)' + (noWrite ? ' [DRY RUN - no writes]' : ''));

  const trees = {};
  const blockedGroups = {};
  const results = [];

  function tree(adGroupId) {
    if (!trees[adGroupId]) trees[adGroupId] = loadItemTree(adGroupId);
    return trees[adGroupId];
  }

  function limitError(bid, oldBid) {
    if (typeof bid !== 'number' || isNaN(bid)) return 'invalid bid';
    if (limits.min_bid !== undefined && bid < limits.min_bid) return 'below min bid';
    if (limits.max_bid !== undefined && bid > limits.max_bid) return 'above max bid';
    if (limits.max_change_pct !== undefined && limits.max_change_pct !== null && oldBid > 0) {
      const pct = Math.abs(bid - oldBid) / oldBid * 100;
      if (pct > limits.max_change_pct + 1e-9) return 'change exceeds ' + limits.max_change_pct + '%';
    }
    return null;
  }

  function ok(note, bid) { return { status: 'applied', applied_max_cpc: bid, note: note }; }
  function fail(error) { return { status: 'failed', error: error }; }

  function applyOne(c) {
    const action = c.action || 'set_bid';
    const id = String(c.product_id).toLowerCase();

    if (c.group_id && blockedGroups[c.group_id] && (action === 'exclude' || action === 'remove_node')) {
      return fail('linked include did not apply');
    }

    const t = tree(c.ad_group_id);
    if (t.error) return fail(t.error);
    const pg = t.items[id];

    if (action === 'set_bid') {
      if (!pg) return fail('product group not found in ad group');
      if (pg.isExcluded()) return fail('product is excluded in this ad group');
      const err = limitError(c.new_max_cpc, c.old_max_cpc);
      if (err) return fail(err);
      const live = pg.getMaxCpc();
      if (c.old_max_cpc !== null && c.old_max_cpc !== undefined && live !== null &&
          Math.abs(live - c.old_max_cpc) > 0.011) {
        return { status: 'conflict', applied_max_cpc: live,
                 error: 'live bid $' + live.toFixed(2) + ' != expected $' + c.old_max_cpc.toFixed(2) };
      }
      if (!noWrite) pg.setMaxCpc(c.new_max_cpc);
      return ok('would set bid', c.new_max_cpc);
    }

    if (action === 'include') {
      const err = limitError(c.new_max_cpc, null);
      if (err) return fail(err);
      if (pg) {
        if (pg.isExcluded()) {
          if (!noWrite) {
            pg.include();
            pg.setMaxCpc(c.new_max_cpc);
          }
          return ok('would re-include', c.new_max_cpc);
        }
        if (!noWrite) pg.setMaxCpc(c.new_max_cpc);
        return ok('already included; would set bid', c.new_max_cpc);
      }
      if (noWrite) return ok('would create item product group', c.new_max_cpc);
      const op = t.parent.newChild().itemIdBuilder().withValue(id).withBid(c.new_max_cpc).build();
      if (!op.isSuccessful()) return fail('create failed: ' + op.getErrors().join('; '));
      t.items[id] = op.getResult();
      return ok('created item product group', c.new_max_cpc);
    }

    if (action === 'exclude') {
      if (pg) {
        if (pg.isExcluded()) return ok('already excluded', null);
        if (!noWrite) pg.exclude();
        return ok('would exclude', null);
      }
      if (noWrite) return ok('would create excluded item product group', null);
      // Carve the item out of "Everything else", then exclude it
      const op = t.parent.newChild().itemIdBuilder().withValue(id).build();
      if (!op.isSuccessful()) return fail('create failed: ' + op.getErrors().join('; '));
      const created = op.getResult();
      created.exclude();
      if (!created.isExcluded()) {
        created.remove();
        return fail('created the item product group but could not exclude it; removed it again');
      }
      t.items[id] = created;
      return ok('created excluded item product group', null);
    }

    if (action === 'remove_node') {
      if (!pg) return ok('already absent', null);
      if (!noWrite) {
        pg.remove();
        delete t.items[id];
      }
      return ok('would remove item product group', null);
    }

    return fail('unknown action ' + action);
  }

  changes.forEach(function (c) {
    let r;
    try {
      r = applyOne(c);
    } catch (e) {
      r = fail('exception: ' + e.message);
    }
    if (c.group_id && c.action === 'include' && r.status !== 'applied') {
      blockedGroups[c.group_id] = true;
    }
    results.push({ id: c.id, status: r.status, applied_max_cpc: r.applied_max_cpc === undefined ? null : r.applied_max_cpc,
                   error: r.error || null });
    Logger.log('  #' + c.id + ' ' + (c.action || 'set_bid') + ' ' + c.product_id + ' in ad group ' + c.ad_group_id +
      ': ' + (noWrite && r.status === 'applied' ? 'PLAN ' + r.note : r.status) +
      (r.applied_max_cpc !== null && r.applied_max_cpc !== undefined ? ' $' + r.applied_max_cpc.toFixed(2) : '') +
      (r.error ? ' - ' + r.error : ''));
  });

  if (noWrite) {
    Logger.log('Dry run: nothing written, results not sent to the server.');
    return;
  }
  const res = apiRequest('post', '/api/bid-changes/results', { results: results });
  Logger.log('✓ Reported ' + res.recorded + ' change result(s)');
}

/**
 * Report every Shopping ad group and its item-ID product groups (biddable or
 * excluded), including paused campaigns, so the server knows current membership.
 */
function pushMembershipSnapshot() {
  const adGroupQuery = `
    SELECT campaign.id, campaign.name, campaign.status, ad_group.id, ad_group.name, ad_group.status
    FROM ad_group
    WHERE campaign.advertising_channel_type = 'SHOPPING'
      AND campaign.status != 'REMOVED'
      AND ad_group.status != 'REMOVED'
  `;
  const adGroups = [];
  const agRows = AdsApp.report(adGroupQuery).rows();
  while (agRows.hasNext()) {
    const row = agRows.next();
    adGroups.push({
      campaign_id: String(row['campaign.id']),
      campaign_name: row['campaign.name'],
      campaign_status: row['campaign.status'],
      ad_group_id: String(row['ad_group.id']),
      ad_group_name: row['ad_group.name'],
      ad_group_status: row['ad_group.status']
    });
  }

  const itemQuery = `
    SELECT
      ad_group.id,
      ad_group_criterion.listing_group.case_value.product_item_id.value,
      ad_group_criterion.negative,
      ad_group_criterion.status,
      ad_group_criterion.cpc_bid_micros,
      ad_group_criterion.effective_cpc_bid_micros
    FROM ad_group_criterion
    WHERE campaign.advertising_channel_type = 'SHOPPING'
      AND campaign.status != 'REMOVED'
      AND ad_group.status != 'REMOVED'
      AND ad_group_criterion.type = 'LISTING_GROUP'
      AND ad_group_criterion.listing_group.type = 'UNIT'
      AND ad_group_criterion.status != 'REMOVED'
  `;
  const items = [];
  const itemRows = AdsApp.report(itemQuery).rows();
  while (itemRows.hasNext()) {
    const row = itemRows.next();
    const itemId = row['ad_group_criterion.listing_group.case_value.product_item_id.value'];
    if (!itemId || String(itemId).trim() === '') continue;  // "Everything else" or other dimensions
    const negative = String(row['ad_group_criterion.negative']).toLowerCase() === 'true';
    const enabled = String(row['ad_group_criterion.status']).toUpperCase() === 'ENABLED';
    const biddable = !negative && enabled;
    items.push({
      ad_group_id: String(row['ad_group.id']),
      product_id: String(itemId).toLowerCase(),
      state: biddable ? 'biddable' : 'excluded',
      max_cpc: biddable ? microsToUsd(row['ad_group_criterion.effective_cpc_bid_micros'] ||
                                      row['ad_group_criterion.cpc_bid_micros']) : null
    });
  }

  Logger.log('Membership snapshot: ' + adGroups.length + ' ad group(s), ' + items.length + ' item product group(s)');
  if (adGroups.length === 0) {
    Logger.log('No Shopping ad groups found; snapshot not sent.');
    return;
  }
  const res = apiRequest('post', '/api/membership/snapshot', { ad_groups: adGroups, items: items });
  Logger.log('✓ Membership snapshot stored (' + res.items + ' items)');
}


/**
 * Test function to preview data without pushing to API
 * Run this from "Preview" to see what data would be sent
 */
function testPreview() {
  Logger.log('========================================');
  Logger.log('TEST PREVIEW MODE');
  Logger.log('========================================');

  const data = fetchCampaignData();

  Logger.log('\n' + 'Data that would be sent to API:');
  Logger.log(JSON.stringify(data, null, 2));

  Logger.log('\n' + 'Total campaigns: ' + data.campaigns.length);

  let totalMetrics = 0;
  for (let i = 0; i < data.campaigns.length; i++) {
    totalMetrics += data.campaigns[i].metrics.length;
  }
  Logger.log('Total metric data points: ' + totalMetrics);

  Logger.log('\n' + '✓ Preview completed');
  Logger.log('To actually push data, run the "main" function');
}
