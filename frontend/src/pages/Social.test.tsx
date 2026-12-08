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
import Social from './Social';

const mockedApi = api as unknown as { get: ReturnType<typeof vi.fn>; post: ReturnType<typeof vi.fn> };

function renderPage() {
  return render(
    <MemoryRouter>
      <AppProvider i18n={{}}>
        <Social />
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
    if (url === '/social/accounts') {
      return Promise.resolve({ data: { connected: true, accounts: [{ id: 7, provider: 'meta', account_type: 'facebook_page', account_name: 'Demo Page', metadata: {} }] } });
    }
    if (url === '/social/configuration') return Promise.resolve({ data: { platforms: [] } });
    return Promise.resolve({ data: {} });
  });
});

afterEach(() => cleanup());

describe('Social publishing handoff', () => {
  it('submits Facebook content to the approval queue instead of the disabled direct-publish endpoint', async () => {
    mockedApi.post.mockResolvedValueOnce({ data: { created: true, action: { id: 44 } } });
    renderPage();

    await screen.findByText('New Facebook post');
    fireEvent.change(screen.getByLabelText('Post'), { target: { value: 'A new collection has arrived.' } });
    fireEvent.change(screen.getByLabelText('Link (optional)'), { target: { value: 'https://store.example/collection' } });
    fireEvent.click(screen.getByRole('button', { name: /submit for approval/i }));

    await waitFor(() => expect(mockedApi.post).toHaveBeenCalledTimes(1));
    expect(mockedApi.post).toHaveBeenCalledWith('/publishing/requests', expect.objectContaining({
      action_type: 'meta_facebook',
      payload: {
        account_id: 7,
        message: 'A new collection has arrived.',
        link: 'https://store.example/collection',
      },
    }));
    expect(mockedApi.post.mock.calls[0][0]).not.toContain('/social/meta/facebook/publish');
  });
});


describe('Unified social approval queue', () => {
  it('submits TikTok media as a pending approval request rather than publishing directly', async () => {
    mockedApi.get.mockImplementation((url: string) => {
      if (url === '/social/accounts') return Promise.resolve({ data: { connected: true, accounts: [
        { id: 7, provider: 'meta', account_type: 'facebook_page', account_name: 'Demo Page', metadata: {} },
        { id: 19, provider: 'tiktok', account_type: 'tiktok', account_name: 'Demo TikTok', metadata: {} },
      ] } });
      if (url === '/social/configuration') return Promise.resolve({ data: { platforms: [] } });
      return Promise.resolve({ data: {} });
    });
    mockedApi.post.mockResolvedValueOnce({ data: { created: true, action: { id: 55, status: 'pending_approval' } } });
    renderPage();

    await screen.findByText('Publish to TikTok');
    fireEvent.change(screen.getByLabelText('Public HTTPS media URL'), { target: { value: 'https://cdn.example.test/clip.mp4' } });
    fireEvent.change(screen.getByLabelText('Caption'), { target: { value: 'Review this clip' } });
    fireEvent.click(screen.getAllByRole('button', { name: /add to approval queue/i })[0]);

    await waitFor(() => expect(mockedApi.post).toHaveBeenCalledTimes(1));
    expect(mockedApi.post).toHaveBeenCalledWith('/publishing/requests', expect.objectContaining({
      action_type: 'social_tiktok',
      payload: expect.objectContaining({ account_id: 19, media_url: 'https://cdn.example.test/clip.mp4', caption: 'Review this clip' }),
    }));
    expect(mockedApi.post.mock.calls[0][0]).not.toContain('/social/tiktok/publish');
  });
});
