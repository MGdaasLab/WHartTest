import { Tree, type TreeProps } from 'antd';

export type AppTreeProps = TreeProps;

/** 统一树封装：默认占满整行，便于点击与键盘操作。 */
export function AppTree({ blockNode = true, ...props }: AppTreeProps) {
  return <Tree {...props} blockNode={blockNode} />;
}
