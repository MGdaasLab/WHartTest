import React from 'react';
import { createRoot } from 'react-dom/client';
import App from './App';
import { HostProvider } from './hooks/useHost';
import './styles.css';
// 样式基线并入构建（J1dwnddMFGY1V3jf）：_ant.scss 是随 React 迁移带来的 antd 统一覆盖、
// _common.scss 是通用面板基线——此前没有任何构建入口引用它们，改动一直静默无效。
import './_ant.scss';
import './_common.scss';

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
