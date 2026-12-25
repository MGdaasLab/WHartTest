import React from 'react';
import { createRoot } from 'react-dom/client';
import App from './App';
import { HostProvider } from './hooks/useHost';
import './styles.css';
import './styles/api-testing.css';

const root = document.getElementById('root');
if (root) {
  createRoot(root).render(
    <React.StrictMode>
      <HostProvider>
        <App />
      </HostProvider>
    </React.StrictMode>,
  );
}
