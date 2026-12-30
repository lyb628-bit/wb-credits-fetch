// 数据出口：把 Workers KV 里的对象按原路径吐出去。
// 页面里 hot.js / credits.js / pics/*.jpg 都是这个域名的子路径，
// 所以只需要把 KV 的 key 原样映射成路径，不需要额外路由表。
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    let key = decodeURIComponent(url.pathname.replace(/^\/+/, ""));
    if (!key) key = "hot.js";

    // 只放行数据文件，别把 KV 当通用文件服务器
    const isImg = /\.(jpe?g|png)$/i.test(key);
    const isJs = /\.js$/i.test(key);
    if (!isImg && !isJs) {
      return new Response("not found", { status: 404 });
    }

    const val = await env.HOT.get(key, isImg ? "arrayBuffer" : "text");
    if (val === null) {
      return new Response("not found", { status: 404 });
    }

    const ct = isImg
      ? (/\.png$/i.test(key) ? "image/png" : "image/jpeg")
      : "application/javascript; charset=utf-8";

    return new Response(val, {
      headers: {
        "Content-Type": ct,
        // 页面本身是 5 分钟一轮的节奏，缓存 30 秒既挡住瞬时重复请求，
        // 又不会让数据看起来比实际更旧。
        "Cache-Control": "public, max-age=30",
        "Access-Control-Allow-Origin": "*",
      },
    });
  },
};
