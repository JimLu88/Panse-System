import React from 'react';
import { createRoot } from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import AccessoryChecklistDrawer from '../src/components/AccessoryChecklistDrawer';
const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
createRoot(document.getElementById('root')!).render(<QueryClientProvider client={client}>
  <AccessoryChecklistDrawer orderId={1} orderNo="TEST-ISOLATED" open onClose={() => {}} />
</QueryClientProvider>);
