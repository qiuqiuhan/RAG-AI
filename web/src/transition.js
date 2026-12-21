/**
 * 路由跳转的唯一入口（侧栏只调这两个函数，不直接碰 router）。
 *
 * 早期这里用 document.startViewTransition 做「整页快照」过渡，现在拿掉了：
 *   1. 点击瞬间要把整页重新栅格化成位图（卡片阴影 + 大面积白底 + 模糊层），
 *      高刷屏上第一帧必然掉，手感是"点了先顿一下"；
 *   2. 交叉淡化期间快照是半透明的，下面的实时页面会透上来，和快照里的新页
 *      差几像素错位叠一层，看起来发虚；
 *   3. 快照期间滚动、hover、按压反馈全部冻结。
 *
 * 现在动画交给 App.vue 的 <transition name="page">：真实 DOM 只动 opacity 和
 * transform，这两个属性走合成线程，240Hz 屏也是满帧，并且全程可交互。
 * 这里只负责跳转本身。
 */
export function go(router, path) {
  return router.push(path)
}

/** 兼容旧调用点：包一层同步/异步函数，不做任何额外处理。 */
export function transitionTo(fn) {
  return fn()
}
