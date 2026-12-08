import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Banner,
  Badge,
  Button,
  BlockStack,
  Box,
  Card,
  InlineGrid,
  InlineStack,
  Layout,
  Page,
  ProgressBar,
  Select,
  Text,
  TextField,
} from '@shopify/polaris';
import api from '../services/api';
import StatCard from '../components/StatCard';
import { CardSkeleton, ErrorBanner, NotConnected, PageSkeleton } from '../components/states';
import { errorMessage, formatDateTime, formatMoney, formatNumber } from '../lib/format';
import { useSession } from '../lib/session';
import { useNavigate } from 'react-router-dom';

type Summary = {
  revenue?: number | null;
  net_sales?: number | null;
  gross_order_value?: number | null;
  orders?: number | null;
  paid_orders?: number | null;
  unpaid_orders?: number | null;
  refunded_orders?: number | null;
  cancelled_orders?: number | null;
  customers?: number | null;
  customer_count_precision?: string | null;
  customer_count_warning?: string | null;
  coverage_warning?: string | null;
  data_complete?: boolean | null;
  product_revenue_note?: string | null;
  average_order_value?: number | null;
  top_products?: Array<{ title?: string | null; sku?: string | null; units_sold?: number | null; revenue?: number | null }> | null;
  recent_sales?: Array<{ id?: string | null; name?: string | null; created_at?: string | null; amount?: number | null; currency?: string | null; financial_status?: string | null; cancelled_at?: string | null; is_cancelled?: boolean }> | null;
};

type MarketingEvent = { id: number; action: string; created_at?: string | null; details?: Record<string, unknown> };
type PublishingActionSummary = { id: number; status: string; action_type: string; created_at?: string | null };
type CampaignAttributionRow = { campaign: string; source: string; medium: string; currency: string; attributed_orders: number; attributed_order_value: number };

const RANGES = [
  { label: 'Last 7 days', value: '7' },
  { label: 'Last 30 days', value: '30' },
  { label: 'Last 90 days', value: '90' },
  { label: 'Last 365 days', value: '365' },
  { label: 'All time', value: 'all' },
  { label: 'Custom range', value: 'custom' },
];

const isoDate = (date: Date) => (
  `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
);

export default function Analytics() {
  const session = useSession();
  const navigate = useNavigate();
  const [range, setRange] = useState('30');
  const [customStart, setCustomStart] = useState('');
  const [customEnd, setCustomEnd] = useState('');
  const [data, setData] = useState<Summary | null>(null);
  const [marketingEvents, setMarketingEvents] = useState<MarketingEvent[]>([]);
  const [publishingActions, setPublishingActions] = useState<PublishingActionSummary[]>([]);
  const [attributionRows, setAttributionRows] = useState<CampaignAttributionRow[]>([]);
  const [attributionLimitations, setAttributionLimitations] = useState<string | null>(null);
  const [attributionLoading, setAttributionLoading] = useState(true);
  const [attributionError, setAttributionError] = useState<string | null>(null);
  const [workflowError, setWorkflowError] = useState<string | null>(null);
  const [workflowLoading, setWorkflowLoading] = useState(true);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const params = useMemo(() => {
    if (range === 'all') return {};
    if (range === 'custom') {
      const value: Record<string, string> = {};
      if (customStart) value.start = customStart;
      if (customEnd) value.end = customEnd;
      return value;
    }
    const start = new Date();
    start.setDate(start.getDate() - Number(range) + 1);
    return { start: isoDate(start), end: isoDate(new Date()) };
  }, [range, customStart, customEnd]);

  const load = useCallback(() => {
    setLoading(true);
    setError(null);
    api
      .get('/analytics/', { params })
      .then((res) => setData(res.data as Summary))
      .catch((err) => setError(errorMessage(err, 'Could not load analytics')))
      .finally(() => setLoading(false));
  }, [params]);

  useEffect(() => {
    if (session.connected) load();
  }, [session.connected, load]);

  useEffect(() => {
    if (!session.connected) return;
    setWorkflowLoading(true);
    Promise.allSettled([api.get('/seo/history'), api.get('/publishing/requests')])
      .then(([history, queue]) => {
        let failed = false;
        if (history.status === 'fulfilled') {
          const rows = history.value.data?.items;
          setMarketingEvents(Array.isArray(rows) ? rows as MarketingEvent[] : []);
        } else failed = true;
        if (queue.status === 'fulfilled') {
          const rows = queue.value.data?.actions;
          setPublishingActions(Array.isArray(rows) ? rows as PublishingActionSummary[] : []);
        } else failed = true;
        setWorkflowError(failed ? 'Some marketing workflow records could not be loaded.' : null);
      })
      .finally(() => setWorkflowLoading(false));
  }, [session.connected]);

  useEffect(() => {
    if (!session.connected) return;
    setAttributionLoading(true);
    setAttributionError(null);
    api.get('/analytics/campaign-attribution', { params })
      .then((response) => {
        const rows = response.data?.rows;
        setAttributionRows(Array.isArray(rows) ? rows as CampaignAttributionRow[] : []);
        setAttributionLimitations(typeof response.data?.limitations === 'string' ? response.data.limitations : null);
      })
      .catch((err) => setAttributionError(errorMessage(err, 'Could not load campaign attribution')))
      .finally(() => setAttributionLoading(false));
  }, [session.connected, params]);

  if (session.loading) return <PageSkeleton title="Analytics" withAside />;
  if (!session.connected) return <NotConnected title="Analytics" error={session.error} />;

  const currency = data?.recent_sales?.find((sale) => sale.currency)?.currency || 'USD';
  const topProducts = data?.top_products ?? [];
  const topRevenue = Math.max(1, ...topProducts.map((product) => product.revenue ?? 0));
  const sales = data?.recent_sales ?? [];
  const pendingApprovals = publishingActions.filter((action) => action.status === 'pending_approval').length;
  const approvedToPublish = publishingActions.filter((action) => action.status === 'approved').length;
  const publishedActions = publishingActions.filter((action) => action.status === 'published').length;
  const reviewActions = publishingActions.filter((action) => action.status === 'needs_review').length;
  const campaignEvents = marketingEvents.filter((event) => event.action.startsWith('marketing.'));
  const campaignPreviews = campaignEvents.filter((event) => event.action === 'marketing.campaign_preview' || event.action === 'marketing.preview').length;
  const recentCampaignProductTitles = new Set(campaignEvents.map((event) => String(event.details?.product_title ?? '').trim().toLocaleLowerCase()).filter(Boolean));
  const salesForCampaignProducts = topProducts.filter((product) => recentCampaignProductTitles.has(String(product.title ?? '').trim().toLocaleLowerCase()));

  return (
    <Page title="Analytics" subtitle="Sales from your Shopify orders">
      <BlockStack gap="400">
        <Card>
          <InlineStack gap="300" blockAlign="end" wrap>
            <Box minWidth="200px">
              <Select label="Date range" options={RANGES} value={range} onChange={setRange} />
            </Box>
            {range === 'custom' && (
              <>
                <TextField label="From" type="date" value={customStart} onChange={setCustomStart} autoComplete="off" />
                <TextField label="To" type="date" value={customEnd} onChange={setCustomEnd} autoComplete="off" />
              </>
            )}
          </InlineStack>
        </Card>

        {error && <ErrorBanner message={error} onRetry={load} />}
        {data?.coverage_warning && (
          <Banner tone="warning" title="Order history may be incomplete">
            <Text as="p">{data.coverage_warning}</Text>
          </Banner>
        )}
        {data?.customer_count_warning && (
          <Banner tone="info" title="Customer count unavailable">
            <Text as="p">{data.customer_count_warning}</Text>
          </Banner>
        )}

        <Card>
          <BlockStack gap="300">
            <InlineStack align="space-between" blockAlign="center" gap="300" wrap>
              <BlockStack gap="050">
                <Text as="h2" variant="headingMd">Marketing workflow performance</Text>
                <Text as="p" variant="bodySm" tone="subdued">Campaign and publishing activity from your latest recorded workflow events.</Text>
              </BlockStack>
              <Button onClick={() => navigate('/publishing')}>Review publishing queue</Button>
            </InlineStack>
            {workflowError && <Banner tone="warning"><Text as="p">{workflowError}</Text></Banner>}
            <InlineGrid columns={{ xs: 2, md: 4 }} gap="300">
              <StatCard label="Campaign previews" value={formatNumber(campaignPreviews)} loading={workflowLoading} helpText="From the latest 50 marketing audit events." />
              <StatCard label="Awaiting approval" value={formatNumber(pendingApprovals)} loading={workflowLoading} />
              <StatCard label="Approved to publish" value={formatNumber(approvedToPublish)} loading={workflowLoading} />
              <StatCard label="Published actions" value={formatNumber(publishedActions)} loading={workflowLoading} />
            </InlineGrid>
            {reviewActions > 0 && <Banner tone="warning" title={`${reviewActions} action${reviewActions === 1 ? '' : 's'} need manual review`}><Text as="p">Check the destination channel before retrying. Mia does not automatically retry uncertain publishing outcomes.</Text></Banner>}
            <Text as="p" variant="bodySm" tone="subdued">These are workflow counts, not marketing-attributed sales. Shopify order revenue is shown separately until reliable campaign attribution is available.</Text>
            {campaignEvents.length > 0 && (
              <BlockStack gap="200">
                <Text as="h3" variant="headingSm">Recent campaign activity</Text>
                {campaignEvents.slice(0, 5).map((event) => (
                  <InlineStack key={event.id} align="space-between" blockAlign="center" gap="300">
                    <BlockStack gap="050">
                      <Text as="span" fontWeight="medium">{String(event.details?.product_title ?? event.action.replace(/[._]/g, ' '))}</Text>
                      <Text as="span" variant="bodySm" tone="subdued">{event.action.replace(/[._]/g, ' ')} · {event.created_at ? formatDateTime(event.created_at) : 'Time unavailable'}</Text>
                    </BlockStack>
                    <Badge tone={String(event.details?.status ?? '').includes('failed') ? 'critical' : 'info'}>{String(event.details?.status ?? 'recorded').replace(/_/g, ' ')}</Badge>
                  </InlineStack>
                ))}
              </BlockStack>
            )}
            {salesForCampaignProducts.length > 0 && (
              <BlockStack gap="200">
                <Text as="h3" variant="headingSm">Store sales for recently marketed products</Text>
                <Text as="p" variant="bodySm" tone="subdued">These products appear in both recent campaign activity and the selected Shopify sales period. This is a product-level comparison, not proof that a campaign generated the sales.</Text>
                {salesForCampaignProducts.slice(0, 5).map((product, index) => (
                  <InlineStack key={`${product.title}-${product.sku}-${index}`} align="space-between" blockAlign="center">
                    <BlockStack gap="050">
                      <Text as="span" fontWeight="medium">{product.title || 'Untitled product'}</Text>
                      <Text as="span" variant="bodySm" tone="subdued">{formatNumber(product.units_sold ?? 0)} units sold</Text>
                    </BlockStack>
                    <Text as="span" numeric>{formatMoney(product.revenue ?? 0, currency)}</Text>
                  </InlineStack>
                ))}
              </BlockStack>
            )}
          </BlockStack>
        </Card>

        <Card>
          <BlockStack gap="300">
            <BlockStack gap="050">
              <Text as="h2" variant="headingMd">Campaign-attributed Shopify orders</Text>
              <Text as="p" variant="bodySm" tone="subdued">Orders recorded with campaign UTM tags in Shopify's order landing or referring URL.</Text>
            </BlockStack>
            {attributionError && <Banner tone="warning"><Text as="p">{attributionError}</Text></Banner>}
            {attributionLoading ? (
              <Text as="p" tone="subdued">Loading campaign attribution…</Text>
            ) : attributionRows.length ? (
              <BlockStack gap="200">
                {attributionRows.map((row) => (
                  <InlineStack key={`${row.campaign}-${row.source}-${row.medium}-${row.currency}`} align="space-between" blockAlign="center" gap="300">
                    <BlockStack gap="050">
                      <Text as="span" fontWeight="medium">{row.campaign}</Text>
                      <Text as="span" variant="bodySm" tone="subdued">{row.source} / {row.medium} · {formatNumber(row.attributed_orders)} attributed orders</Text>
                    </BlockStack>
                    <Text as="span" numeric>{formatMoney(row.attributed_order_value, row.currency)}</Text>
                  </InlineStack>
                ))}
              </BlockStack>
            ) : (
              <Text as="p" tone="subdued">No Shopify orders with campaign UTM tags have been recorded for this period yet.</Text>
            )}
            {attributionLimitations && <Text as="p" variant="bodySm" tone="subdued">{attributionLimitations}</Text>}
            <Banner tone="info"><Text as="p">This is last-touch URL-tag evidence from Shopify order creation. Values are gross initial order totals, not net sales after refunds; this is not view-through attribution or proof of causality. Collection begins after this feature is deployed.</Text></Banner>
          </BlockStack>
        </Card>

        <InlineGrid columns={{ xs: 2, md: 4 }} gap="400">
          <StatCard
            label="Net sales"
            value={formatMoney(data?.net_sales ?? data?.revenue ?? 0, currency)}
            helpText="Shopify current subtotal after returns/refunds; tax treatment follows store settings."
            loading={loading}
          />
          <StatCard
            label="Gross order value"
            value={formatMoney(data?.gross_order_value ?? 0, currency)}
            helpText="Non-cancelled orders before returns/refunds; includes unpaid orders."
            loading={loading}
          />
          <StatCard
            label="Orders"
            value={formatNumber(data?.orders ?? 0)}
            helpText={data ? `Paid ${data.paid_orders ?? 0} · unpaid ${data.unpaid_orders ?? 0} · cancelled ${data.cancelled_orders ?? 0}` : undefined}
            loading={loading}
          />
          <StatCard label="Average net paid order value" value={formatMoney(data?.average_order_value ?? 0, currency)} loading={loading} />
          <StatCard
            label="Customers"
            value={data?.customers == null ? '—' : `${formatNumber(data.customers)}${data.customer_count_precision?.toUpperCase() === 'AT_LEAST' ? '+' : ''}`}
            helpText={data?.customer_count_precision?.toUpperCase() === 'AT_LEAST' ? 'Shopify reports this as a minimum count.' : 'Shopify customer count.'}
            loading={loading}
          />
        </InlineGrid>

        <Layout>
          <Layout.Section>
            {loading ? (
              <CardSkeleton lines={8} />
            ) : (
              <Card>
                <BlockStack gap="400">
                  <Text as="h2" variant="headingMd">Top products by sales</Text>
                  {data?.product_revenue_note && <Text as="p" variant="bodySm" tone="subdued">{data.product_revenue_note}</Text>}
                  {topProducts.length === 0 ? (
                    <Text as="p" tone="subdued">No sales in this period.</Text>
                  ) : (
                    topProducts.map((product, index) => (
                      <BlockStack key={`${product.title}-${product.sku}-${index}`} gap="150">
                        <InlineStack align="space-between" gap="300" wrap={false}>
                          <Box minWidth="0" width="100%">
                            <Text as="span" fontWeight="medium" truncate>{product.title || 'Untitled product'}</Text>
                          </Box>
                          <Text as="span" numeric>{formatMoney(product.revenue ?? 0, currency)}</Text>
                        </InlineStack>
                        <ProgressBar progress={((product.revenue ?? 0) / topRevenue) * 100} size="small" tone="primary" />
                        <Text as="span" variant="bodySm" tone="subdued">
                          {`${formatNumber(product.units_sold ?? 0)} units${product.sku && product.sku !== 'N/A' ? ` · ${product.sku}` : ''}`}
                        </Text>
                      </BlockStack>
                    ))
                  )}
                </BlockStack>
              </Card>
            )}
          </Layout.Section>
          <Layout.Section variant="oneThird">
            {loading ? (
              <CardSkeleton lines={6} />
            ) : (
              <Card>
                <BlockStack gap="300">
                  <Text as="h2" variant="headingMd">Latest sales</Text>
                  {sales.length === 0 ? (
                    <Text as="p" tone="subdued">No sales in this period.</Text>
                  ) : (
                    sales.slice(0, 8).map((sale, index) => (
                      <InlineStack key={sale.id || index} align="space-between" blockAlign="center">
                        <BlockStack gap="050">
                          <Text as="span" fontWeight="medium">{sale.name || 'Order'}</Text>
                          <Text as="span" variant="bodySm" tone="subdued">{formatDateTime(sale.created_at)}</Text>
                          {sale.is_cancelled ? (
                            <Badge tone="critical">Cancelled</Badge>
                          ) : sale.financial_status ? (
                            <Badge tone={['PAID', 'PARTIALLY_REFUNDED'].includes(sale.financial_status) ? 'success' : 'warning'}>
                              {sale.financial_status.replace(/_/g, ' ')}
                            </Badge>
                          ) : null}
                        </BlockStack>
                        <Text as="span" numeric>{formatMoney(sale.amount, sale.currency || currency)}</Text>
                      </InlineStack>
                    ))
                  )}
                </BlockStack>
              </Card>
            )}
          </Layout.Section>
        </Layout>
      </BlockStack>
    </Page>
  );
}
