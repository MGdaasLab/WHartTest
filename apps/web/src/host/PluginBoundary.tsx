import React, { Component, Suspense } from 'react';

interface PluginBoundaryProps {
  pluginId: string;
  slotId?: string;
  children: React.ReactNode;
}

interface PluginBoundaryState {
  hasError: boolean;
  errorMessage: string;
}

/**
 * Isolates each plugin contribution so a crash in one plugin card/tab never
 * white-screens the host shell (PLUGIN-ARCHITECTURE §5.1.4 & §5.4).
 */
export class PluginBoundary extends Component<PluginBoundaryProps, PluginBoundaryState> {
  constructor(props: PluginBoundaryProps) {
    super(props);
    this.state = { hasError: false, errorMessage: '' };
  }

  static getDerivedStateFromError(error: Error): PluginBoundaryState {
    return { hasError: true, errorMessage: error.message || 'Unknown error' };
  }

  render() {
    if (this.state.hasError) {
      return (
        <div
          className="panel"
          data-plugin-error={this.props.pluginId}
          style={{ padding: '12px 14px', fontSize: 'var(--fs-xs)'}}
        >
          <strong>插件 {this.props.pluginId} 渲染失败</strong>
          {this.props.slotId ? <span>（插槽：{this.props.slotId}）</span> : null}
          <div style={{ marginTop: 4, opacity: 0.75 }}>{this.state.errorMessage}</div>
        </div>
      );
    }

    return (
      <Suspense fallback={<div className="panel" style={{ padding: 12 }}>加载组件中…</div>}>
        {this.props.children}
      </Suspense>
    );
  }
}
