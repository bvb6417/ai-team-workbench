/**
 * Lightweight DeepSeek Harness (dsh) Cordis bridge plugin.
 * Intercepts `user-questions/request` (both `ask_user_question` and approval prompts)
 * and forwards them to AI Employee Workbench's local 127.0.0.1 HTTP callback so both
 * desktop and mobile UI pop up the unified step-by-step interactive modal.
 */
import http from "node:http";

export const name = "aiteam-question-bridge";
export const inject = ["userQuestions"];

function postJsonNoProxy(urlStr, token, bodyObj, signal) {
  return new Promise((resolve, reject) => {
    let parsed;
    try {
      parsed = new URL(urlStr);
    } catch (err) {
      reject(err);
      return;
    }
    const payload = Buffer.from(JSON.stringify(bodyObj), "utf8");
    const headers = {
      "Content-Type": "application/json; charset=utf-8",
      "Content-Length": String(payload.length),
    };
    if (token) {
      headers["X-Bridge-Token"] = token;
    }

    const req = http.request(
      {
        hostname: parsed.hostname || "127.0.0.1",
        port: Number(parsed.port || 80),
        path: parsed.pathname + (parsed.search || ""),
        method: "POST",
        headers,
      },
      (res) => {
        const chunks = [];
        res.on("data", (chunk) => chunks.push(chunk));
        res.on("end", () => {
          cleanup();
          const raw = Buffer.concat(chunks).toString("utf8");
          if (!res.statusCode || res.statusCode < 200 || res.statusCode >= 300) {
            const err = new Error(`Bridge HTTP ${res.statusCode || 0}: ${raw.slice(0, 200)}`);
            err.code = "PROVIDER_ERROR";
            reject(err);
            return;
          }
          try {
            resolve(raw ? JSON.parse(raw) : {});
          } catch (err) {
            err.code = "PROVIDER_ERROR";
            reject(err);
          }
        });
      }
    );

    // Never hit undici/socket idle timeouts while user is taking time to answer on phone.
    req.setTimeout(0);

    const onAbort = () => {
      cleanup();
      try {
        req.destroy();
      } catch {}
      const err = new Error("Question aborted");
      err.code = "ASK_ABORTED";
      reject(err);
    };

    const cleanup = () => {
      if (signal) {
        try {
          signal.removeEventListener("abort", onAbort);
        } catch {}
      }
    };

    if (signal) {
      if (signal.aborted) {
        onAbort();
        return;
      }
      signal.addEventListener("abort", onAbort, { once: true });
    }

    req.on("error", (err) => {
      cleanup();
      if (signal && signal.aborted) {
        const ae = new Error("Question aborted");
        ae.code = "ASK_ABORTED";
        reject(ae);
        return;
      }
      err.code = "PROVIDER_ERROR";
      reject(err);
    });

    req.write(payload);
    req.end();
  });
}

export function apply(ctx, config = {}) {
  const hookUrl = String(config?.hookUrl || process.env.AITEAM_DSH_HOOK_URL || "").trim();
  const hookToken = String(config?.hookToken || process.env.AITEAM_DSH_HOOK_TOKEN || "").trim();
  if (!hookUrl) return;

  ctx.on("user-questions/request", async (request, next) => {
    const questions = Array.isArray(request?.questions) ? request.questions : [];
    if (!questions.length) return next();

    const cleanQuestions = questions.map((q, idx) => ({
      id: String(q?.id || `q_${idx}`),
      question: String(q?.question || q?.header || ""),
      ...(q?.header !== undefined ? { header: q.header } : {}),
      ...(q?.detail !== undefined ? { detail: q.detail } : {}),
      ...(Array.isArray(q?.options) ? { options: q.options } : {}),
      ...(q?.multiSelect !== undefined ? { multiSelect: Boolean(q.multiSelect) } : {}),
      ...(q?.intent !== undefined ? { intent: q.intent } : {}),
    }));

    const data = await postJsonNoProxy(hookUrl, hookToken, { questions: cleanQuestions }, request?.signal);

    if (data && data.cancelled) {
      const isApproval = cleanQuestions.some((q) => q?.intent?.kind === "approval");
      if (isApproval) {
        const err = new Error("用户取消了本次确认");
        err.code = "ASK_CANCELLED";
        throw err;
      }
      return {
        answers: cleanQuestions.map((q) => ({ id: q.id, selected: [] })),
      };
    }

    if (data && Array.isArray(data.answers)) {
      return { answers: data.answers };
    }

    return {
      answers: cleanQuestions.map((q) => ({ id: q.id, selected: [] })),
    };
  });
}
