import G6 from '@antv/g6';
import { Button, Spin } from 'antd';
import { ZoomInOutlined, ZoomOutOutlined, CompressOutlined, ExpandOutlined, FullscreenOutlined } from '@ant-design/icons';
import { useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import type { IntlShape } from 'react-intl';
import _ from 'lodash';
import { intl } from '@/utils/intl';
import { config, registerConfigDataNodes } from './G6register';
import { appenAutoShapeListener, addServerIconsToOBProxy, addIconsToZone, addIconsToCluster } from './helper';
import type { ConfigTopoNode } from './configDataHelper';
import styles from './index.less';

export default function TopologyGraph({ data, loading, embedded, children, messageIntl = intl }: {
  data: ConfigTopoNode | null;
  loading?: boolean;
  embedded?: boolean;
  children?: ReactNode;
  messageIntl?: IntlShape;
}) {
  const graph = useRef<any>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLDivElement>(null);
  const [zoom, setZoom] = useState(1);
  const [isFullscreen, setIsFullscreen] = useState(false);

  //Initialize g6
  const init = (topoData: any) => {
    const container = canvasRef.current;
    if (!container) return;

    const width = container.scrollWidth || 1280;
    const height = container.scrollHeight || 500;

    graph.current = new G6.TreeGraph({ ...config(width, height), container });

    // 注册基于 configData 的自定义节点
    registerConfigDataNodes();

    G6.registerEdge('flow-line', {
      draw(cfg, group) {
        const startPoint = cfg.startPoint!;
        const endPoint = cfg.endPoint!;
        const { style } = cfg;
        const shape = group.addShape('path', {
          attrs: {
            stroke: style!.stroke,
            path: [
              ['M', startPoint.x, startPoint.y], //M: Move to
              ['L', startPoint.x, (startPoint.y + endPoint.y) / 2], // L:line to
              ['L', endPoint.x, (startPoint.y + endPoint.y) / 2],
              ['L', endPoint.x, endPoint.y],
            ],
          },
        });

        return shape;
      },
    });

    // 使用传入的拓扑图数据
    if (topoData) {
      graph.current.data(_.cloneDeep(topoData));
      graph.current.render();
      // 自动适应视图
      graph.current.fitView();

      appenAutoShapeListener(graph.current);
      // 为 OBProxy 节点添加图标
      addServerIconsToOBProxy(graph.current);
      // 为 Zone 节点添加图标
      addIconsToZone(graph.current);
      // 为 Cluster 节点添加图标
      addIconsToCluster(graph.current);
    }
  };

  // 缩放功能
  const handleZoomIn = () => {
    if (graph.current) {
      const currentZoom = graph.current.getZoom();
      const newZoom = Math.min(currentZoom * 1.2, 1.6);
      graph.current.zoomTo(newZoom);
      setZoom(newZoom);
    }
  };

  const handleZoomOut = () => {
    if (graph.current) {
      const currentZoom = graph.current.getZoom();
      const newZoom = Math.max(currentZoom / 1.2, 0.2);
      graph.current.zoomTo(newZoom);
      setZoom(newZoom);
    }
  };

  const handleFitView = () => {
    if (graph.current) {
      graph.current.fitView();
      const currentZoom = graph.current.getZoom();
      setZoom(currentZoom);
    }
  };

  // 全屏功能
  const handleFullscreen = async () => {
    if (!containerRef.current) return;

    try {
      if (!isFullscreen) {
        // 进入全屏
        if (containerRef.current.requestFullscreen) {
          await containerRef.current.requestFullscreen();
        } else if ((containerRef.current as any).webkitRequestFullscreen) {
          await (containerRef.current as any).webkitRequestFullscreen();
        } else if ((containerRef.current as any).mozRequestFullScreen) {
          await (containerRef.current as any).mozRequestFullScreen();
        } else if ((containerRef.current as any).msRequestFullscreen) {
          await (containerRef.current as any).msRequestFullscreen();
        }
      } else {
        // 退出全屏
        if (document.exitFullscreen) {
          await document.exitFullscreen();
        } else if ((document as any).webkitExitFullscreen) {
          await (document as any).webkitExitFullscreen();
        } else if ((document as any).mozCancelFullScreen) {
          await (document as any).mozCancelFullScreen();
        } else if ((document as any).msExitFullscreen) {
          await (document as any).msExitFullscreen();
        }
      }
    } catch (error) {
      console.error('Fullscreen error:', error);
    }
  };

  // 监听全屏状态变化
  useEffect(() => {
    const handleFullscreenChange = () => {
      const isCurrentlyFullscreen = !!(
        document.fullscreenElement ||
        (document as any).webkitFullscreenElement ||
        (document as any).mozFullScreenElement ||
        (document as any).msFullscreenElement
      );
      setIsFullscreen(isCurrentlyFullscreen);


    };

    document.addEventListener('fullscreenchange', handleFullscreenChange);
    document.addEventListener('webkitfullscreenchange', handleFullscreenChange);
    document.addEventListener('mozfullscreenchange', handleFullscreenChange);
    document.addEventListener('MSFullscreenChange', handleFullscreenChange);

    return () => {
      document.removeEventListener('fullscreenchange', handleFullscreenChange);
      document.removeEventListener('webkitfullscreenchange', handleFullscreenChange);
      document.removeEventListener('mozfullscreenchange', handleFullscreenChange);
      document.removeEventListener('MSFullscreenChange', handleFullscreenChange);
    };
  }, []);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    let previousWidth = canvas.clientWidth;
    let previousHeight = canvas.clientHeight;
    const resize = new ResizeObserver(() => {
      const { clientWidth, clientHeight } = canvas;
      if (clientWidth && clientHeight && graph.current &&
          (clientWidth !== previousWidth || clientHeight !== previousHeight)) {
        previousWidth = clientWidth;
        previousHeight = clientHeight;
        graph.current.changeSize(clientWidth, clientHeight);
        graph.current.fitView();
      }
    });
    resize.observe(canvas);
    return () => resize.disconnect();
  }, []);

  // 监听缩放变化
  useEffect(() => {
    if (graph.current) {
      const handleZoom = () => {
        const currentZoom = graph.current.getZoom();
        setZoom(currentZoom);
      };
      graph.current.on('viewportchange', handleZoom);
      return () => {
        graph.current?.off('viewportchange', handleZoom);
      };
    }
  }, [graph.current]);

  // 初始化图表和更新数据
  useEffect(() => {
    if (data) {
      if (!graph.current) {
        // 首次初始化
        init(data);
        const currentZoom = graph.current?.getZoom();
        if (currentZoom) {
          setZoom(currentZoom);
        }
      } else {
        // 数据更新
        graph.current.changeData(_.cloneDeep(data));
        graph.current.fitView();

        // 为 OBProxy 节点添加图标
        addServerIconsToOBProxy(graph.current);
        // 为 Zone 节点添加图标
        addIconsToZone(graph.current);
        // 为 Cluster 节点添加图标
        addIconsToCluster(graph.current);

        const currentZoom = graph.current.getZoom();
        setZoom(currentZoom);
      }
    }
    // 清理函数：组件卸载时销毁图表
    return () => {
      if (graph.current) {
        graph.current.destroy();
        graph.current = null;
      }
    };
  }, [data]);
  return (
    <div
      ref={containerRef}
      style={{
        position: 'relative',
        height: embedded && !isFullscreen ? 360 : '100vh',
        backgroundColor: isFullscreen ? '#fff' : 'transparent'
      }}
      className={isFullscreen ? styles.fullscreenContainer : ''}
    >
      <div className={styles.topoCanvas} ref={canvasRef} />
      <Spin
        spinning={Boolean(loading || !data)}
        size="large"
        className={styles.topoSpin}
      />
      {/* 控制按钮 */}
      <div className={styles.topoControls}>
        <Button.Group>
          <Button
            icon={<ZoomOutOutlined />}
            onClick={handleZoomOut}
            disabled={!graph.current}
            title={messageIntl.formatMessage({
              id: 'OBD.pages.components.TopoComponent.ZoomOut',
              defaultMessage: '缩小',
            })}
          />
          <Button
            onClick={handleFitView}
            disabled={!graph.current}
            title={messageIntl.formatMessage({
              id: 'OBD.pages.components.TopoComponent.FitView',
              defaultMessage: '适应视图',
            })}
          >
            {Math.round(zoom * 100)}%
          </Button>
          <Button
            icon={<ZoomInOutlined />}
            onClick={handleZoomIn}
            disabled={!graph.current}
            title={messageIntl.formatMessage({
              id: 'OBD.pages.components.TopoComponent.ZoomIn',
              defaultMessage: '放大',
            })}
          />
          <Button
            icon={isFullscreen ? <CompressOutlined /> : <FullscreenOutlined />}
            onClick={handleFullscreen}
            title={messageIntl.formatMessage({
              id: isFullscreen
                ? 'OBD.pages.components.TopoComponent.ExitFullscreen'
                : 'OBD.pages.components.TopoComponent.Fullscreen',
              defaultMessage: isFullscreen ? '退出全屏' : '全屏',
            })}
          />
        </Button.Group>
      </div>
      {children}
    </div>
  );
}
