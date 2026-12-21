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

    // Apply max CPC changes queued from Claude before pulling fresh data,
    // so this run's product push already reports the new bids.
    try {
      applyBidChanges();
    } catch (bidError) {
      Logger.log('✗ Bid changes skipped - ' + bidError.message);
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


/**
 * Test function to preview data without pushing to API
 * Run this from "Preview" to see what data would be sent
 */
// ========== MAX CPC CHANGES ==========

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

/**
 * Fetch max CPC changes queued on the server (via the Claude connector),
 * apply them to product groups, and report the results back.
 *
 * Safety:
 * - Re-checks the server's bid limits before writing.
 * - Skips (status "conflict") any product whose live bid no longer matches the
 *   bid the change was based on, e.g. because it was edited in the Google Ads UI.
 * - In Preview mode nothing is written or reported.
 */
function applyBidChanges() {
  const pending = apiRequest('get', '/api/bid-changes/pending');
  const changes = pending.changes || [];
  const limits = pending.limits || {};
  if (changes.length === 0) {
    Logger.log('No queued bid changes.');
    return;
  }

  const isPreview = AdsApp.getExecutionInfo().isPreview();
  Logger.log('Applying ' + changes.length + ' queued bid change(s)' + (isPreview ? ' [PREVIEW - no writes]' : ''));

  const byAdGroup = {};
  changes.forEach(function (c) {
    (byAdGroup[c.ad_group_id] = byAdGroup[c.ad_group_id] || []).push(c);
  });

  const results = [];
  const handled = {};

  function report(change, status, appliedMaxCpc, error) {
    handled[change.id] = true;
    results.push({ id: change.id, status: status, applied_max_cpc: appliedMaxCpc, error: error || null });
    Logger.log('  #' + change.id + ' ' + change.product_id + ': ' + status +
      (appliedMaxCpc !== null && appliedMaxCpc !== undefined ? ' $' + appliedMaxCpc.toFixed(2) : '') +
      (error ? ' - ' + error : ''));
  }

  function limitError(change) {
    const bid = change.new_max_cpc;
    if (typeof bid !== 'number' || isNaN(bid)) return 'invalid bid';
    if (limits.min_bid !== undefined && bid < limits.min_bid) return 'below min bid';
    if (limits.max_bid !== undefined && bid > limits.max_bid) return 'above max bid';
    if (limits.max_change_pct !== undefined && limits.max_change_pct !== null && change.old_max_cpc > 0) {
      const pct = Math.abs(bid - change.old_max_cpc) / change.old_max_cpc * 100;
      if (pct > limits.max_change_pct + 1e-9) return 'change exceeds ' + limits.max_change_pct + '%';
    }
    return null;
  }

  Object.keys(byAdGroup).forEach(function (adGroupId) {
    const wanted = {};
    byAdGroup[adGroupId].forEach(function (c) {
      wanted[String(c.product_id).toLowerCase()] = c;
    });

    const adGroups = AdsApp.shoppingAdGroups().withIds([Number(adGroupId)]).get();
    if (!adGroups.hasNext()) {
      byAdGroup[adGroupId].forEach(function (c) { report(c, 'failed', null, 'ad group not found'); });
      return;
    }

    const productGroups = adGroups.next().productGroups().get();
    while (productGroups.hasNext()) {
      const pg = productGroups.next();
      if (pg.isExcluded() || pg.isOtherCase()) continue;
      if (String(pg.getDimension()).toUpperCase() !== 'ITEM_ID') continue;

      const change = wanted[String(pg.getValue()).toLowerCase()];
      if (!change || handled[change.id]) continue;

      const err = limitError(change);
      if (err) {
        report(change, 'failed', null, err);
        continue;
      }

      const live = pg.getMaxCpc();
      if (change.old_max_cpc !== null && Math.abs(live - change.old_max_cpc) > 0.011) {
        report(change, 'conflict', live, 'live bid $' + live.toFixed(2) + ' != expected $' + change.old_max_cpc.toFixed(2));
        continue;
      }

      if (!isPreview) {
        pg.setMaxCpc(change.new_max_cpc);
      }
      report(change, 'applied', change.new_max_cpc);
    }

    byAdGroup[adGroupId].forEach(function (c) {
      if (!handled[c.id]) report(c, 'failed', null, 'product group not found in ad group');
    });
  });

  if (isPreview) {
    Logger.log('Preview mode: results not sent to the server.');
    return;
  }
  const res = apiRequest('post', '/api/bid-changes/results', { results: results });
  Logger.log('✓ Reported ' + res.recorded + ' bid change result(s)');
}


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
