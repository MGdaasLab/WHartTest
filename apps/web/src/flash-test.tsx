import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Button, Space } from 'antd';
import './styles/app.scss';
import { AntdProvider } from './host/AntdProvider';
import { AuthProvider } from './host/AuthProvider';
import { ThemeProvider } from './host/ThemeProvider';
import { AppDialog } from './host/AppDialog';

function Demo() {
  const [open, setOpen] = useState(false);
  return (
    <AntdProvider>
      <AuthProvider>
        <ThemeProvider>
        <div style={{ padding: 40 }}>
          <Space>
            <Button data-test="open" onClick={() => setOpen(true)}>
              open
            </Button>
          </Space>
          <AppDialog
            open={open}
            onClose={() => setOpen(false)}
            title="测试弹窗"
            footer={
              <Button onClick={() => setOpen(false)} data-autofocus>
                关闭
              </Button>
            }
          >
            <p>弹窗内容</p>
          </AppDialog>
        </div>
      </ThemeProvider>
      </AuthProvider>
    </AntdProvider>
  );
}

createRoot(document.getElementById('root')!).render(<Demo />);

