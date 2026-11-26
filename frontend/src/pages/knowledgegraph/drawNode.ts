/**
 * @file 图谱节点绘制（nodeCanvasObject 的函数体）
 * @description 自 `pages/KnowledgeGraph.tsx` 的 `nodeCanvasObject` useCallback 拆分
 * （overhaul-plan 5.5）。坐标守卫、高关联度外发光环、搜索高亮环、
 * 选中/悬停光环、玻璃珠质感（外发光 + 径向渐变 + 高光点）、首字与标签绘制的
 * 顺序与数值全部保留。
 *
 * ★ 第一条守卫（无坐标 / 非有限坐标直接 return）是被测试压住的白屏路径：
 * 真实 canvas 对 `undefined` / `NaN` 直接抛 TypeError，力导向布局起步阶段
 * 节点坐标就是 undefined。拆分时不得删改。
 *
 * ────────────────────────────────────────────────────────────────────────
 * ★★ 性能批次 1：新增**大图降级路径**（`state.lowDetail`）
 *
 * 真 Chromium 实测（`npm run perf:graph`，1181 节点 / 260 边，**每帧强制重绘**）：
 *
 *     改前  72.69 ms（13.8 fps）｜ p95 122.10 ms ｜ 掉帧 41/42
 *     改后  35.71 ms（28.0 fps）｜ p95  61.90 ms
 *
 * 改前逐帧 canvas 调用：`createRadialGradient` 1322 次、`measureText` 1097 次、
 * `roundRect` 1097 次。消融归因（同口径）：关掉节点阴影 -10.1 ms、
 * 关掉玻璃渐变 -4.7 ms、两者都关 -14.6 ms。
 *
 * 于是大图时：
 *   - **阴影只给"值得突出"的节点**（枢纽 / 选中 / 悬停 / 创建目标）；
 *     其余用一次实心填充的廉价光晕代替逐像素模糊。
 *   - **玻璃径向渐变整段跳过**（它的成本不只是新建对象：往渐变上加色标
 *     同样昂贵 —— 消融时"只缓存对象、仍每帧加色标"让帧时间从 62 ms 涨到
 *     **4937 ms**，见 `e2e/graph-perf-probe.spec.ts` 里那段说明）。
 *
 * `lowDetail` 为 false 时，本文件的行为与拆分前**逐字一致** ——
 * 阈值（`types.ts` 的 `LARGE_GRAPH_NODES = 300`）远高于一切既有小图场景。
 */
import {
  type ForceGraphNode,
  CARD_TYPE_SHAPES,
  CARD_TYPE_INITIALS,
  drawNodeShapePath,
  getGraphCanvasTokens,
  getNodeSize,
} from '../../components/graph/types';
import type { MessageKey } from '../../i18n/translate';
import { cardTypeColors as CARD_TYPE_COLORS, FALLBACK_CATEGORY_COLOR } from '../../utils/labels';

/** 节点绘制依赖的页面状态（选中/悬停/创建目标/搜索命中） */
export interface NodeDrawState {
  selectedNode: ForceGraphNode | null;
  hoverNode: ForceGraphNode | null;
  createMode: boolean;
  createFirstNode: ForceGraphNode | null;
  createSecondNode: ForceGraphNode | null;
  /**
   * 搜索命中的节点 id 集合。
   *
   * 性能批次 1 从 `GraphSearchNode[]` 改成 `Set`：原先是
   * `searchResults.some(r => r.id === node.id)`，**每个节点每帧**都要线性扫一遍
   * 搜索结果（1181 节点 × 最多 20 条 = 每帧两万多次比较）。改成集合后是 O(1)。
   */
  searchResultIds: ReadonlySet<string>;
  /** 是否走大图降级路径（见文件头） */
  lowDetail: boolean;
  /**
   * 翻译函数（由 `useCanvasObjects` 从 `useTranslation()` 注入）。
   *
   * 为什么是**注入**而不是让本文件 `import { translate }`：
   * canvas 里没有 hook，而"切语言后画布要重画"这条只能靠 React 的依赖数组表达 ——
   * `t` 的引用随语言变化，于是 `nodeCanvasObject` 换新引用、force-graph 重绘。
   * 注入还让本文件保持纯函数：测试传一个假 `t` 就能断言"画上去的是什么字"。
   */
  t: (key: MessageKey) => string;
}

/** 自定义节点绘制 */
export function drawGraphNode(
  node: ForceGraphNode,
  ctx: CanvasRenderingContext2D,
  globalScale: number,
  state: NodeDrawState,
) {
  const {
    selectedNode,
    hoverNode,
    createMode,
    createFirstNode,
    createSecondNode,
    searchResultIds,
    // C5（2026-11-20）：lowDetail 不再参与绘制判据——
    // 关掉默认发光后，小图与大图走同一条路径（只给枢纽/选中/悬停高成本装饰）。
    // 保留在 NodeDrawState 类型里：useCanvasObjects 仍传它，删掉会破坏调用方签名。
    t,
  } = state;

  // 力导向布局过程中节点坐标可能为 undefined/NaN，跳过无效坐标避免 canvas 抛错
  if (node.x == null || node.y == null || !Number.isFinite(node.x) || !Number.isFinite(node.y)) {
    return;
  }
  const size = getNodeSize(node);
  const color = CARD_TYPE_COLORS[node.card_type] || FALLBACK_CATEGORY_COLOR;
  const shape = CARD_TYPE_SHAPES[node.card_type] || 'circle';

  /**
   * 节点里的**首字**。
   *
   * ⚠️ `CARD_TYPE_INITIALS` 存的是 i18n 键（`graphTypes.nodeConcept` 这类），
   * 不是文案 —— i18n 阶段 3 把它的值从「概/式/问/定」换成了键名，
   * 而画布这条路径**没有 `t()`**，于是节点中间一度直接画出
   * `graphTypes.nodeConcept`（2026-11-07 用户看到的就是这个）。
   */
  const initialKey = CARD_TYPE_INITIALS[node.card_type];
  const initial = initialKey ? t(initialKey) : '';

  const isSelected = selectedNode?.id === node.id;
  const isHovered = hoverNode?.id === node.id;
  const isCreateTarget =
    createMode && (createFirstNode?.id === node.id || createSecondNode?.id === node.id);
  const isHub = (node.relation_count || 0) >= 3;
  // 搜索高亮
  const isSearchHit = searchResultIds.has(node.id);

  /**
   * 本节点是否用得起高成本装饰（阴影 + 玻璃渐变）。
   *
   * C5（2026-11-20，主人拍板「关掉，完全不影响视觉体验」）：
   * 此前的判据是 `!lowDetail || isHub || ...`——小图（≤300 节点）时
   * **每个节点**都走 shadowBlur，帧渲染成本比关掉高 33%（消融实测）。
   * 现改为**始终只给少数值得突出的节点**（枢纽/选中/悬停/待创建），
   * 它们是常数个，与节点总数无关。普通节点用廉价光晕（观感几乎一致）。
   */
  const richDetail = isHub || isSelected || isHovered || isCreateTarget;

  // 高关联度节点静态外发光环
  if (isHub) {
    ctx.beginPath();
    ctx.arc(node.x!, node.y!, size + 3, 0, 2 * Math.PI);
    ctx.fillStyle = `${color}1f`;
    ctx.fill();
  }

  // 搜索高亮环
  if (isSearchHit && !isSelected && !isHovered) {
    ctx.beginPath();
    ctx.arc(node.x!, node.y!, size + 5, 0, 2 * Math.PI);
    ctx.fillStyle = 'rgba(201, 169, 89, 0.15)';
    ctx.fill();
  }

  // 选中/悬停时绘制金色光环
  if (isSelected || isHovered || isCreateTarget) {
    ctx.beginPath();
    ctx.arc(node.x!, node.y!, size + 4 / globalScale, 0, 2 * Math.PI);
    ctx.fillStyle = 'rgba(201, 169, 89, 0.25)';
    ctx.fill();
  }

  // 节点主体（玻璃珠质感：增强外发光 + 径向渐变内透光 + 反射高光点）
  if (richDetail) {
    ctx.save();
    ctx.shadowColor = `${color}80`;
    ctx.shadowBlur = 8 / globalScale;
    ctx.shadowOffsetX = 0;
    ctx.shadowOffsetY = 1.5 / globalScale;

    drawNodeShapePath(ctx, shape, node.x!, node.y!, size);
    ctx.fillStyle = color;
    ctx.fill();
    ctx.restore();
  } else {
    // 廉价光晕：一次实心填充代替逐像素模糊（形状 + 半径都跟着类型走，观感同源）
    drawNodeShapePath(ctx, shape, node.x!, node.y!, size + 2 / globalScale);
    ctx.fillStyle = `${color}30`;
    ctx.fill();

    drawNodeShapePath(ctx, shape, node.x!, node.y!, size);
    ctx.fillStyle = color;
    ctx.fill();
  }

  // 玻璃内透光：左上高光 → 透明（径向渐变叠加，营造玻璃珠内部透光感）
  if (richDetail) {
    drawNodeShapePath(ctx, shape, node.x!, node.y!, size);
    const glassGrad = ctx.createRadialGradient(
      node.x! - size * 0.35,
      node.y! - size * 0.35,
      size * 0.1,
      node.x!,
      node.y!,
      size,
    );
    glassGrad.addColorStop(0, 'rgba(255, 255, 255, 0.55)');
    glassGrad.addColorStop(0.5, 'rgba(255, 255, 255, 0.12)');
    glassGrad.addColorStop(1, 'rgba(255, 255, 255, 0)');
    ctx.fillStyle = glassGrad;
    ctx.fill();
  }

  // 玻璃珠深色边缘（轮廓）—— 批次 E4：改读 `--graph-ink-faint`（淡墨）。
  // 原值是 `rgba(0, 0, 0, 0.14)`：alpha 与令牌**逐字相同**，只是色相从纯黑
  // 换成墨阶的 `rgba(26, 26, 46, …)`（同一枚令牌也用在 minimap 的连线上）。
  drawNodeShapePath(ctx, shape, node.x!, node.y!, size);
  ctx.strokeStyle = getGraphCanvasTokens().inkFaint;
  ctx.lineWidth = 1 / globalScale;
  ctx.stroke();

  // 玻璃反射高光点（左上）
  ctx.beginPath();
  ctx.arc(
    node.x! - size * 0.32,
    node.y! - size * 0.38,
    Math.max(size * 0.22, 1.2 / globalScale),
    0,
    2 * Math.PI,
  );
  ctx.fillStyle = 'rgba(255, 255, 255, 0.85)';
  ctx.fill();

  // 选中/悬停时金色描边
  if (isSelected || isHovered || isCreateTarget) {
    drawNodeShapePath(ctx, shape, node.x!, node.y!, size);
    ctx.strokeStyle = '#c9a959';
    ctx.lineWidth = 2 / globalScale;
    ctx.stroke();
  }

  // 搜索高亮描边
  if (isSearchHit && !isSelected && !isHovered) {
    drawNodeShapePath(ctx, shape, node.x!, node.y!, size);
    ctx.strokeStyle = '#c9a959';
    ctx.lineWidth = 1.5 / globalScale;
    ctx.stroke();
  }

  // 节点内显示类型首字
  if (size >= 8 && initial) {
    const fontSize = Math.max(size * 0.9, 6 / globalScale);
    ctx.font = `600 ${fontSize}px -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = 'rgba(255, 255, 255, 0.85)';
    ctx.fillText(initial, node.x!, node.y! + 0.5 / globalScale);
  }

  // 标签
  if (globalScale > 0.8 || isHovered || isSelected) {
    const label = node.title;
    const fontSize = Math.max(12 / globalScale, 3);
    ctx.font = `500 ${fontSize}px -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif`;
    const textWidth = ctx.measureText(label).width;
    const bgWidth = textWidth + 6 / globalScale;
    const bgHeight = fontSize + 4 / globalScale;

    ctx.fillStyle = 'rgba(255, 255, 255, 0.92)';
    ctx.beginPath();
    ctx.roundRect(
      node.x! - bgWidth / 2,
      node.y! + size + 2 / globalScale,
      bgWidth,
      bgHeight,
      3 / globalScale,
    );
    ctx.fill();

    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    ctx.fillStyle = isSelected || isHovered ? '#0f3460' : '#1a1a2e';
    ctx.fillText(label, node.x!, node.y! + size + 4 / globalScale);
  }

  // 性能批次 1 删掉了这里的一句 `node.__bckgDimensions = [size * 2.4, size * 2.4]`。
  //
  // 它是每节点每帧新建一个数组（1181 节点 = 每帧 1181 次分配），而**没有任何消费者**：
  // 在 `force-graph` / `react-force-graph-2d` / `react-kapsule` / `kapsule` /
  // `accessor-fn` / `bezier-js` 的 dist 里搜 `__bckgDimensions` 是 0 命中，
  // 本仓库 `src/` 里也是 0 命中（本文件的指针命中区由 `GraphCanvas.tsx` 的
  // `nodePointerAreaPaint` 显式提供，框架的默认实现根本没被用到）。
  // 结论：它是旧版 API 留下的死赋值，删掉不改任何行为。
}
