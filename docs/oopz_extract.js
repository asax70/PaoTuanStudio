/**
 * Oopz 凭据提取脚本（在 https://web.oopz.cn 已登录页面的 F12 Console 中运行）
 *
 * 用途：读取网页 localStorage 中的会话信息生成凭据骨架，并 hook 一次 Web Crypto 签名，
 *       在你随后正常发送一条消息时自动拿到 RSA 私钥（PKCS#8 base64），输出完整 JSON。
 * 安全提示：输出内容包含你的账号私钥与登录态签名，仅粘贴到你自己电脑的跑团Studio界面，
 *           切勿发到群聊、公网或提交到代码仓库。
 */
(async () => {
  const out = {
    person_uid: "",
    jwt_token: "",
    device_id: "",
    private_key: "",
    agora_app_id: "358eebceadb94c2a9fd91ecd7b341602",
  };

  try {
    const rawStore = localStorage.getItem("session__OopzSession") || "{}";
    const parsed = JSON.parse(rawStore);
    const sess = (parsed && parsed.state && parsed.state.session) || parsed.session || parsed || {};

    // 遍历 session 对象，兼容 Oopz 前端字段命名变化
    const findKey = (obj, candidates, depth) => {
      if (!obj || typeof obj !== "object" || depth > 4) return "";
      for (const k of candidates) {
        if (obj[k] && typeof obj[k] === "string") return obj[k];
      }
      for (const v of Object.values(obj)) {
        if (v && typeof v === "object") {
          const hit = findKey(v, candidates, depth + 1);
          if (hit) return hit;
        }
      }
      return "";
    };

    out.person_uid = findKey(sess, ["uid", "personUid", "person_uid"], 0);
    out.jwt_token = findKey(sess, ["signature", "jwtToken", "jwt", "token"], 0);
    out.device_id = findKey(sess, ["deviceId", "device_id"], 0);
  } catch (e) {
    console.warn("读取 localStorage session 失败：", e);
  }

  // 拦截 SubtleCrypto.sign：在下一次请求签名时导出私钥（若网页使用不可导出的 CryptoKey 则无法导出）
  const origSign = crypto.subtle.sign.bind(crypto.subtle);
  crypto.subtle.sign = async (alg, key, data) => {
    try {
      if (key && key.type === "private" && key.extractable && !out.private_key) {
        const pkcs8 = await crypto.subtle.exportKey("pkcs8", key);
        const bytes = new Uint8Array(pkcs8);
        let bin = "";
        for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
        out.private_key = btoa(bin);
        console.log("%c[跑团Studio] 已捕获 RSA 私钥！最终完整凭据 JSON 如下，请全量复制：", "color:#0b6dd3;font-weight:bold");
        console.log(JSON.stringify(out, null, 2));
      }
    } catch (err) {
      console.warn("导出私钥失败：", err);
    }
    return origSign(alg, key, data);
  };

  console.log("%c[跑团Studio] 凭据骨架已生成：", "color:#0b6dd3;font-weight:bold");
  console.log(JSON.stringify(out, null, 2));
  if (!out.private_key) {
    console.log(
      "%c[跑团Studio] 接下来请在当前 Oopz 网页里随便发送一条消息（触发签名），私钥会自动补全并再次打印完整 JSON。",
      "color:#aa6300"
    );
  }
  return out;
})();
