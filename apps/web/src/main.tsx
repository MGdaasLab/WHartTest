import React from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import './styles/app.scss';

const rootEl = document.getElementById('root') || document.getElementById('app');
if (rootEl) {
  createRoot(rootEl).render(
    <React.StrictMode>
      <App />
    </React.StrictMode>,
  );
}
