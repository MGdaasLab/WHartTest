import { Drawer, type DrawerProps } from 'antd';
import { usePluginModalMask } from '../../hooks/usePluginModalMask';

export type AppDrawerProps = DrawerProps;

/** 统一抽屉封装：默认右侧滑出、440px 宽，关闭按钮居右。 */
export function AppDrawer({
  placement = 'right',
  size = 440,
  closable,
  styles,
  ...props
}: AppDrawerProps) {
  usePluginModalMask(Boolean(props.open));
  const drawerClosable =
    closable === false
      ? false
      : {
          ...(typeof closable === 'object' && closable !== null ? closable : {}),
          placement: 'end',
        } satisfies NonNullable<AppDrawerProps['closable']>;

  return (
    <Drawer
      {...props}
      placement={placement}
      size={size}
      closable={drawerClosable}
      styles={(stylesInfo) => {
        const callerStyles = typeof styles === 'function' ? styles(stylesInfo) : styles;

        return {
          ...callerStyles,
          header: {
            padding: '10px 16px',
            ...callerStyles?.header,
          },
        };
      }}
    />
  );
}
