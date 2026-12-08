// @vitest-environment jsdom
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { AppProvider } from '@shopify/polaris';
import { MemoryRouter } from 'react-router-dom';

vi.mock('../services/api', () => ({ default: { get: vi.fn(), post: vi.fn() } }));
vi.mock('../lib/session', () => ({
  useSession: () => ({ loading: false, connected: true, shopDomain: 'demo.myshopify.com', scopes: null, error: null, refresh: vi.fn() }),
}));
vi.mock('../lib/toast', () => ({ showToast: vi.fn() }));

import api from '../services/api';
import Marketing from './Marketing';

const mockedApi = api as unknown as { get: ReturnType<typeof vi.fn>; post: ReturnType<typeof vi.fn> };

function renderPage() {
  return render(
    <MemoryRouter>
      <AppProvider i18n={{}}>
        <Marketing />
      </AppProvider>
    </MemoryRouter>,
  );
}

beforeAll(() => {
  if (!window.matchMedia) {
    window.matchMedia = (query: string) => ({ matches: false, media: query, onchange: null, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent() { return false; } });
  }
  globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} unobserve() {} disconnect() {} };
  if (!window.scrollTo) window.scrollTo = () => {};
});

beforeEach(() => {
  mockedApi.get.mockReset();
  mockedApi.post.mockReset();
  mockedApi.get.mockImplementation((url: string) => {
    if (url === '/seo/history') return Promise.resolve({ data: { items: [] } });
    if (url.startsWith('/products/')) {
      return Promise.resolve({ data: { data: { products: { edges: [{ node: { id: 'gid://shopify/Product/123', title: 'Garden Kit', status: 'ACTIVE' } }] } } } });
    }
    return Promise.resolve({ data: {} });
  });
});

afterEach(() => cleanup());

describe('Guided marketing campaign brief', () => {
  it('passes objective, audience, and tone into the full campaign generation request', async () => {
    mockedApi.post.mockResolvedValueOnce({
      data: {
        product: { id: 'gid://shopify/Product/123', title: 'Garden Kit' },
        seo: { seo_title: 'Garden Kit', meta_description: 'A garden kit for home growing.', optimized_title: 'Garden Kit', optimized_description_html: '<p>Garden kit details.</p>' },
        marketing: { product_title: 'Garden Kit', facebook: { copy: 'Discover the Garden Kit.', cta: 'Learn More' }, instagram: { copy: 'A closer look at the Garden Kit.', cta: 'Learn More' } },
        creative: { image: null },
        campaign_tracking: { campaign_id: 'mia-campaign-abc123', source: 'mia', medium: 'social', url: 'https://store.example/products/garden-kit?utm_source=mia&utm_medium=social&utm_campaign=mia-campaign-abc123' },
      },
    });
    renderPage();

    await screen.findByText('Build your campaign');
    fireEvent.change(screen.getByLabelText('Campaign objective'), { target: { value: 'awareness' } });
    fireEvent.change(screen.getByLabelText('Brand voice'), { target: { value: 'educational' } });
    fireEvent.change(screen.getByLabelText('Intended audience'), { target: { value: 'New home gardeners' } });
    fireEvent.click(screen.getByRole('button', { name: /build campaign package/i }));

    await waitFor(() => expect(mockedApi.post).toHaveBeenCalledWith('/seo/full-campaign', {
      product_id: 'gid://shopify/Product/123',
      brief: { objective: 'awareness', audience: 'New home gardeners', tone: 'educational' },
    }));
    await screen.findByLabelText('Campaign tracking URL');
    expect((screen.getByLabelText('Campaign tracking URL') as HTMLInputElement).value).toBe('https://store.example/products/garden-kit?utm_source=mia&utm_medium=social&utm_campaign=mia-campaign-abc123');
  });
});
