// =========================================================================
// DENSELESS — WORKSPACE (merged: UI state + real API wiring)
// =========================================================================

// ---- Topic ID -----------------------------------------------------------
// ⚠️ Parsed from the URL (/workspace/{topic_id}) — no data-topic-id
// attribute exists in the current markup. Fragile if the route shape
// changes; tell me and I'll switch to a data attribute instead.
console.log("Workspace.js: I'm working");

function getTopicIdFromUrl() {
  const segments = window.location.pathname.split("/").filter(Boolean);
  return segments[segments.length - 1];
}

// ⚠️ Assuming the JSON API is mounted at /api/workspace, per your outline.
// Confirm against main.py — if wrong, this is the only line to change.
const API_BASE = "/workspace";

// ---- Small typed errors so the UI layer can branch on failure kind ------
class ConflictError extends Error {}
class StillProcessingError extends Error {}
class NoTokensError extends Error {}

const AppState = {
  topicId: getTopicIdFromUrl(),

  chatConversations: [], // populated from the server, no mock data
  conversationsLoadError: false,

  activeThreadIndex: null,
  activeView: "HISTORY", // "HISTORY" | "SETUP" | "CHAT"
  sourceMode: "original", // "original" | "condensed" -> from_condensed_notes

  isSending: false,

  // Remembers the exact payload of a message that failed to send, so a
  // retry reuses the SAME message_id — this is what makes the backend's
  // idempotency guarantee actually hold end-to-end.
  failedMessage: null,
};

// =========================================================================
// API LAYER
// =========================================================================

async function fetchConversations(topicId) {
  const res = await fetch(`${API_BASE}/${topicId}/conversations`, {
    method: "GET",
    credentials: "same-origin",
  });
  if (!res.ok) throw new Error(`Failed to load conversations (${res.status})`);
  return res.json(); // List[ConversationSummary]
}

async function fetchConversationMessages(topicId, chatId) {
  const res = await fetch(`${API_BASE}/${topicId}/conversations/${chatId}`, {
    method: "GET",
    credentials: "same-origin",
  });
  if (!res.ok) throw new Error(`Failed to load conversation (${res.status})`);
  return res.json(); // ConversationHistoryResponse { id, name, turn_count, messages }
}

async function createNewChat(topicId, chatName) {
  const payload = { id: crypto.randomUUID(), name: chatName };

  const res = await fetch(`${API_BASE}/${topicId}/conversations`, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });

  if (res.ok) return res.json(); // ConversationResponse
  if (res.status === 409) {
    throw new ConflictError(
      "A conversation with this name already exists for this topic.",
    );
  }
  throw new Error(`Failed to create chat (${res.status})`);
}

async function postMessageToServer(
  topicId,
  chatId,
  messageId,
  message,
  isCondensed,
) {
  const payload = {
    message_id: messageId,
    message,
    from_condensed_notes: isCondensed,
  };

  const res = await fetch(
    `${API_BASE}/${topicId}/conversations/${chatId}/message`,
    {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );

  if (res.ok) return res.json(); // SendMessageResponse { chat_id, answer }
  if (res.status === 409) {
    throw new StillProcessingError(
      "This message is currently being processed.",
    );
  }
  if (res.status === 402) {
    throw new NoTokensError(
      "You have no tokens remaining. Please upgrade your plan.",
    );
  }
  // 503 and anything else: treat as retryable — the message_id makes a
  // retry safe regardless of which server-side step actually failed.
  throw new Error(`Failed to send message (${res.status})`);
}

// =========================================================================
// HELPERS
// =========================================================================

function formatNumber(n) {
  return n.toLocaleString("en-US");
}

function formatRelativeTime(isoString) {
  if (!isoString) return "";
  const then = new Date(isoString).getTime();
  const diffSec = Math.max(0, Math.floor((Date.now() - then) / 1000));

  if (diffSec < 60) return "Just now";
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin} minute${diffMin === 1 ? "" : "s"} ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr} hour${diffHr === 1 ? "" : "s"} ago`;
  const diffDay = Math.floor(diffHr / 24);
  if (diffDay === 1) return "Yesterday";
  if (diffDay < 7) return `${diffDay} days ago`;
  return new Date(isoString).toLocaleDateString();
}

function updateSourceToggleUI() {
  const isCondensed = AppState.sourceMode === "condensed";

  document.querySelectorAll(".source-toggle-label").forEach((el) => {
    el.textContent = isCondensed ? "Source: Condensed" : "Source: Original";
  });
  document.querySelectorAll(".source-toggle-option").forEach((el) => {
    el.setAttribute("aria-checked", String(isCondensed));
  });
  document.querySelectorAll(".source-toggle-switch").forEach((el) => {
    el.classList.toggle("bg-primary", isCondensed);
    el.classList.toggle("bg-outline-variant", !isCondensed);
    const knob = el.querySelector(".source-toggle-knob");
    if (knob) {
      knob.style.transform = isCondensed
        ? "translateX(18px)"
        : "translateX(2px)";
    }
  });
}

function toggleSourceMode() {
  AppState.sourceMode =
    AppState.sourceMode === "condensed" ? "original" : "condensed";
  updateSourceToggleUI();
}

// =========================================================================
// RENDER
// =========================================================================

function renderWorkspace() {
  const { chatConversations, activeThreadIndex, activeView } = AppState;
  const activeThread =
    activeThreadIndex !== null ? chatConversations[activeThreadIndex] : null;

  const viewSets = [
    {
      history: "chat-history-view",
      setup: "new-chat-setup-container",
      messages: "chat-messages-container",
      chatHeader: "chat-view-header",
      chatTitle: "chat-view-active-title",
      form: "desktop-ai-assistant-form",
      input: "desktop-ai-assistant-input",
    },
    {
      history: "mobile-chat-history-view",
      setup: "mobile-new-chat-setup-container",
      messages: "mobile-chat-messages-container",
      chatHeader: "mobile-chat-view-header",
      chatTitle: "mobile-chat-view-active-title",
      form: "mobile-ai-assistant-form",
      input: "mobile-ai-assistant-input",
    },
  ];

  viewSets.forEach((ids) => {
    const historyView = document.getElementById(ids.history);
    const setupContainer = document.getElementById(ids.setup);
    const messagesContainer = document.getElementById(ids.messages);
    const chatHeader = document.getElementById(ids.chatHeader);
    const chatTitle = document.getElementById(ids.chatTitle);
    const form = document.getElementById(ids.form);
    const input = document.getElementById(ids.input);

    if (!historyView || !setupContainer || !messagesContainer || !form) return;

    historyView.classList.toggle("hidden", activeView !== "HISTORY");
    historyView.classList.toggle("flex", activeView === "HISTORY");

    setupContainer.classList.toggle("hidden", activeView !== "SETUP");
    setupContainer.classList.toggle("flex", activeView === "SETUP");

    messagesContainer.classList.toggle("hidden", activeView !== "CHAT");
    messagesContainer.classList.toggle("flex", activeView === "CHAT");

    if (chatHeader) {
      chatHeader.classList.toggle("hidden", activeView !== "CHAT");
      chatHeader.classList.toggle("flex", activeView === "CHAT");
    }
    if (chatTitle)
      chatTitle.textContent = activeThread ? activeThread.name : "";

    form.classList.toggle("hidden", activeView !== "CHAT");
    if (input) input.disabled = AppState.isSending;
  });

  // --- Conversation list (desktop + mobile) ---
  ["chat-list-container", "mobile-chat-list-container"].forEach((listId) => {
    const chatList = document.getElementById(listId);
    if (!chatList) return;

    chatList.innerHTML = "";

    if (AppState.conversationsLoadError) {
      chatList.innerHTML = `<p class="font-body-sm text-body-sm text-on-surface-variant text-center py-lg">Couldn't load conversations. Refresh to try again.</p>`;
      return;
    }

    if (chatConversations.length === 0) {
      chatList.innerHTML = `<p class="font-body-sm text-body-sm text-on-surface-variant text-center py-lg">No conversations yet. Start a new chat to begin.</p>`;
      return;
    }

    chatConversations.forEach((conversation, index) => {
      const container = document.createElement("div");
      const isActive = index === activeThreadIndex;

      container.className =
        "border rounded-xl p-md shadow-sm cursor-pointer transition-all flex flex-col gap-1.5";
      container.classList.add(
        ...(isActive
          ? ["bg-primary-fixed", "border-primary", "text-on-primary-fixed"]
          : [
              "bg-surface",
              "border-outline-variant",
              "text-on-surface",
              "hover:border-primary",
            ]),
      );

      container.innerHTML = `
        <div class="flex items-start justify-between gap-xs">
          <h3 class="font-body-md text-body-md font-bold truncate ${isActive ? "text-on-primary-fixed" : "text-on-surface"}">
            ${conversation.name}
          </h3>
          ${isActive ? '<span class="min-w-[10px] min-h-[10px] rounded-full bg-primary mt-1 shrink-0"></span>' : ""}
        </div>
        <p class="text-[14px] font-medium tracking-wide ${isActive ? "text-on-primary-fixed opacity-70" : "text-on-surface-variant opacity-70"}">
          ${formatRelativeTime(conversation.updated_at || conversation.created_at)} · ${conversation.turn_count || 0} message${conversation.turn_count === 1 ? "" : "s"}
        </p>
      `;

      container.addEventListener("click", () => openConversation(index));
      chatList.appendChild(container);
    });
  });

  // --- Message thread (desktop + mobile) ---
  ["chat-messages-container", "mobile-chat-messages-container"].forEach(
    (containerId) => {
      const chatContainer = document.getElementById(containerId);
      if (!chatContainer || !activeThread) return;

      const inner = document.createElement("div");
      inner.className = "flex flex-col gap-md min-w-0";

      if (activeThread.loadError) {
        inner.innerHTML = `<p class="font-body-sm text-body-sm text-on-surface-variant text-center py-lg">Couldn't load this conversation. Try selecting it again.</p>`;
      } else {
        (activeThread.messages || []).forEach((msg) => {
          // Robust to whatever role string the backend uses for the AI turn —
          // only "human" is ever produced by the person, so anything else is AI.
          const isAI = msg.role !== "human";
          const wrapper = document.createElement("div");
          wrapper.className = `flex flex-col gap-xs min-w-0${isAI ? "" : " items-end"}`;

          const label = document.createElement("span");
          label.className =
            "font-label-caps text-label-caps text-on-surface-variant font-bold";
          label.textContent = isAI ? "Denseless AI" : "You";

          const bubble = document.createElement("div");
          bubble.className = isAI
            ? "bg-surface-container-high text-on-surface p-sm rounded-xl rounded-tl-none font-body-sm max-w-[85%] break-words whitespace-pre-wrap"
            : "bg-primary text-on-primary p-sm rounded-xl rounded-tr-none font-body-sm max-w-[85%] break-words whitespace-pre-wrap";
          if (msg.failed) bubble.classList.add("opacity-50");
          bubble.textContent = msg.content;

          wrapper.appendChild(label);
          wrapper.appendChild(bubble);
          inner.appendChild(wrapper);
        });

        if (
          AppState.isSending &&
          activeThreadIndex ===
            (AppState.failedMessage?.threadIndex ?? activeThreadIndex)
        ) {
          const typing = document.createElement("div");
          typing.className = "flex flex-col gap-xs";
          typing.innerHTML = `
          <span class="font-label-caps text-label-caps text-on-surface-variant font-bold">Denseless AI</span>
          <div class="bg-surface-container-high text-on-surface-variant p-sm rounded-xl rounded-tl-none font-body-sm max-w-[85%] italic">
            Thinking…
          </div>
        `;
          inner.appendChild(typing);
        }

        if (
          AppState.failedMessage &&
          AppState.failedMessage.threadIndex === activeThreadIndex
        ) {
          const retryBanner = document.createElement("div");
          retryBanner.className =
            "flex items-center justify-between gap-sm bg-error-container/20 border border-error text-error rounded-lg px-sm py-xs";
          retryBanner.innerHTML = `
          <span class="font-body-sm text-body-sm">Message failed to send.</span>
          <button type="button" class="retry-send-btn font-body-sm font-bold underline">Retry</button>
        `;
          retryBanner
            .querySelector(".retry-send-btn")
            .addEventListener("click", retryFailedMessage);
          inner.appendChild(retryBanner);
        }
      }

      chatContainer.innerHTML = "";
      chatContainer.appendChild(inner);
      chatContainer.scrollTop = chatContainer.scrollHeight;
    },
  );
}

// =========================================================================
// VIEW TRANSITIONS
// =========================================================================

function triggerNewChatSetup() {
  AppState.activeView = "SETUP";
  AppState.activeThreadIndex = null;
  renderWorkspace();
}

function cancelNewChatSetup() {
  AppState.activeView = "HISTORY";
  renderWorkspace();
}

function backToHistory() {
  AppState.activeView = "HISTORY";
  renderWorkspace();
}

async function proceedToNewChat(topicInput) {
  const name = topicInput ? topicInput.value.trim() : "";
  if (!name) {
    alert("Please give your chat a name before starting.");
    return;
  }

  const submitBtn =
    topicInput && topicInput.id === "new-chat-topic-input"
      ? document.getElementById("start-convo-btn")
      : document.getElementById("mobile-start-convo-btn");
  if (submitBtn) submitBtn.disabled = true;

  try {
    const newChat = await createNewChat(AppState.topicId, name);
    AppState.chatConversations.unshift({
      id: newChat.id,
      name: newChat.name,
      turn_count: newChat.turn_count || 0,
      created_at: newChat.created_at,
      updated_at: newChat.created_at,
      messages: [], // real chats start empty — no canned greeting
    });
    AppState.activeThreadIndex = 0;
    AppState.activeView = "CHAT";
    if (topicInput) topicInput.value = "";
    renderWorkspace();
  } catch (err) {
    if (err instanceof ConflictError) {
      alert(err.message);
    } else {
      console.error("Failed to create chat:", err);
      alert("Couldn't create the conversation. Please try again.");
    }
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
}

async function openConversation(index) {
  const convo = AppState.chatConversations[index];
  if (!convo) return;

  AppState.activeThreadIndex = index;
  AppState.activeView = "CHAT";
  renderWorkspace();

  if (convo.messages) return; // already loaded

  try {
    const history = await fetchConversationMessages(AppState.topicId, convo.id);
    convo.messages = history.messages || [];
    convo.turn_count = history.turn_count ?? convo.turn_count;
  } catch (err) {
    console.error("Failed to load conversation history:", err);
    convo.messages = [];
    convo.loadError = true;
  }
  renderWorkspace();
}

// =========================================================================
// MESSAGING
// =========================================================================

async function sendChatMessage(input) {
  if (!input || AppState.isSending) return;

  const prompt = input.value.trim();
  if (!prompt) return;

  if (
    AppState.activeThreadIndex === null ||
    !AppState.chatConversations[AppState.activeThreadIndex]
  ) {
    console.error("sendChatMessage: no active thread selected");
    return;
  }

  const activeThread = AppState.chatConversations[AppState.activeThreadIndex];
  const threadIndex = AppState.activeThreadIndex;
  const chatId = activeThread.id;
  const topicId = AppState.topicId;
  const messageId = crypto.randomUUID();
  const isCondensed = AppState.sourceMode === "condensed";

  input.value = "";
  activeThread.messages = activeThread.messages || [];
  activeThread.messages.push({ role: "human", content: prompt });
  AppState.isSending = true;
  AppState.failedMessage = null;
  renderWorkspace();

  try {
    const data = await postMessageToServer(
      topicId,
      chatId,
      messageId,
      prompt,
      isCondensed,
    );
    activeThread.messages.push({ role: "ai", content: data.answer });
    activeThread.turn_count = (activeThread.turn_count || 0) + 1;
    activeThread.updated_at = new Date().toISOString();
  } catch (err) {
    activeThread.messages.pop(); // remove the optimistic bubble by default
    if (err instanceof NoTokensError) {
      alert(err.message);
    } else if (err instanceof StillProcessingError) {
      // The message *was* received server-side — restore it, no retry needed.
      activeThread.messages.push({ role: "human", content: prompt });
      alert(
        "The AI is still working on a reply to this message. Please wait a moment.",
      );
    } else {
      // Any other failure (503, network drop, etc.) — safe to retry with
      // the same message_id, since the idempotency check only cares about
      // message_id, not what actually failed.
      activeThread.messages.push({
        role: "human",
        content: prompt,
        failed: true,
      });
      AppState.failedMessage = {
        threadIndex,
        topicId,
        chatId,
        messageId,
        prompt,
        isCondensed,
      };
      console.error("Message send failed, retry available:", err);
    }
  } finally {
    AppState.isSending = false;
    renderWorkspace();
  }
}

async function retryFailedMessage() {
  const fm = AppState.failedMessage;
  if (!fm) return;
  const activeThread = AppState.chatConversations[fm.threadIndex];
  if (!activeThread) return;

  AppState.isSending = true;
  AppState.failedMessage = null;
  renderWorkspace();

  try {
    const data = await postMessageToServer(
      fm.topicId,
      fm.chatId,
      fm.messageId,
      fm.prompt,
      fm.isCondensed,
    );
    const failedMsg = [...activeThread.messages]
      .reverse()
      .find((m) => m.role === "human" && m.failed && m.content === fm.prompt);
    if (failedMsg) delete failedMsg.failed;
    activeThread.messages.push({ role: "ai", content: data.answer });
  } catch (err) {
    if (err instanceof NoTokensError) {
      alert(err.message);
    } else if (err instanceof StillProcessingError) {
      alert(
        "The AI is still working on a reply to this message. Please wait a moment.",
      );
    } else {
      AppState.failedMessage = fm; // restore the banner so it can be retried again
      console.error("Retry failed again:", err);
    }
  } finally {
    AppState.isSending = false;
    renderWorkspace();
  }
}

// =========================================================================
// INIT
// =========================================================================

document.addEventListener("DOMContentLoaded", async () => {
  updateSourceToggleUI();
  renderWorkspace();

  try {
    const conversations = await fetchConversations(AppState.topicId);
    AppState.chatConversations = conversations.map((c) => ({
      id: c.id,
      name: c.name,
      turn_count: c.turn_count,
      created_at: c.created_at,
      updated_at: c.updated_at,
      // messages loaded lazily when opened
    }));
  } catch (err) {
    console.error("Failed to load conversation list:", err);
    AppState.conversationsLoadError = true;
  }
  renderWorkspace();

  // --- Tab toggling (unchanged) ---
  const tabOriginal = document.getElementById("tab-original");
  const tabCondensed = document.getElementById("tab-condensed");
  const contentOriginal = document.getElementById("content-original");
  const contentCondensed = document.getElementById("content-condensed");

  if (tabOriginal && tabCondensed && contentOriginal && contentCondensed) {
    tabOriginal.addEventListener("click", () => {
      contentOriginal.classList.remove("hidden");
      contentCondensed.classList.add("hidden");
      tabOriginal.className =
        "px-2 pb-4 pt-5 font-body-sm text-body-sm font-bold border-b-[3px] border-primary transition-colors text-primary";
      tabCondensed.className =
        "px-2 pb-4 pt-5 font-body-sm text-body-sm font-bold transition-colors border-b-[3px] border-transparent hover:text-primary text-on-surface-variant";
    });

    tabCondensed.addEventListener("click", () => {
      contentOriginal.classList.add("hidden");
      contentCondensed.classList.remove("hidden");
      tabCondensed.className =
        "px-2 pb-4 pt-5 font-body-sm text-body-sm font-bold border-b-[3px] border-primary transition-colors text-primary";
      tabOriginal.className =
        "px-2 pb-4 pt-5 font-body-sm text-body-sm font-bold transition-colors border-b-[3px] border-transparent hover:text-primary text-on-surface-variant";
    });
  }

  // --- Mobile modal open/close (unchanged) ---
  const mobileAiAssistantBtn = document.getElementById(
    "mobile-ai-assistant-btn",
  );
  const mobileAiAssistantModal = document.getElementById(
    "mobile-ai-assistant-modal",
  );
  const closeMobileAiAssistantBtn = document.getElementById(
    "close-mobile-ai-assistant-btn",
  );

  function openMobileAiAssistant() {
    mobileAiAssistantModal.classList.remove("hidden");
    mobileAiAssistantModal.classList.add("flex");
    mobileAiAssistantBtn.setAttribute("aria-expanded", "true");
    renderWorkspace();
    const focusTarget =
      AppState.activeView === "CHAT"
        ? document.getElementById("mobile-ai-assistant-input")
        : document.getElementById("mobile-new-chat-btn-secondary");
    if (focusTarget) focusTarget.focus();
  }

  function closeMobileAiAssistant() {
    mobileAiAssistantModal.classList.add("hidden");
    mobileAiAssistantModal.classList.remove("flex");
    mobileAiAssistantBtn.setAttribute("aria-expanded", "false");
    mobileAiAssistantBtn.focus();
  }

  if (mobileAiAssistantBtn)
    mobileAiAssistantBtn.addEventListener("click", openMobileAiAssistant);
  if (closeMobileAiAssistantBtn)
    closeMobileAiAssistantBtn.addEventListener("click", closeMobileAiAssistant);
  if (mobileAiAssistantModal) {
    mobileAiAssistantModal.addEventListener("click", (event) => {
      if (event.target === mobileAiAssistantModal) closeMobileAiAssistant();
    });
  }
  document.addEventListener("keydown", (event) => {
    if (
      mobileAiAssistantModal &&
      event.key === "Escape" &&
      !mobileAiAssistantModal.classList.contains("hidden")
    ) {
      closeMobileAiAssistant();
    }
  });

  // --- New chat / setup / back navigation (desktop + mobile) ---
  const newChatBtn = document.getElementById("new-chat-btn");
  const newChatBtnSecondary = document.getElementById("new-chat-btn-secondary");
  const cancelSetupBtn = document.getElementById("cancel-setup-btn");
  const backToHistoryBtn = document.getElementById("back-to-history-btn");
  const startConvoBtn = document.getElementById("start-convo-btn");
  const topicInput = document.getElementById("new-chat-topic-input");

  const mobileNewChatBtn = document.getElementById("mobile-new-chat-btn");
  const mobileNewChatBtnSecondary = document.getElementById(
    "mobile-new-chat-btn-secondary",
  );
  const mobileBackToHistoryBtn = document.getElementById(
    "mobile-back-to-history-btn",
  );
  const mobileStartConvoBtn = document.getElementById("mobile-start-convo-btn");
  const mobileTopicInput = document.getElementById(
    "mobile-new-chat-topic-input",
  );

  if (newChatBtn) newChatBtn.addEventListener("click", triggerNewChatSetup);
  if (newChatBtnSecondary)
    newChatBtnSecondary.addEventListener("click", triggerNewChatSetup);
  if (mobileNewChatBtn)
    mobileNewChatBtn.addEventListener("click", triggerNewChatSetup);
  if (mobileNewChatBtnSecondary)
    mobileNewChatBtnSecondary.addEventListener("click", triggerNewChatSetup);

  if (cancelSetupBtn)
    cancelSetupBtn.addEventListener("click", cancelNewChatSetup);
  if (backToHistoryBtn)
    backToHistoryBtn.addEventListener("click", backToHistory);
  if (mobileBackToHistoryBtn)
    mobileBackToHistoryBtn.addEventListener("click", backToHistory);

  if (startConvoBtn)
    startConvoBtn.addEventListener("click", () => proceedToNewChat(topicInput));
  if (mobileStartConvoBtn)
    mobileStartConvoBtn.addEventListener("click", () =>
      proceedToNewChat(mobileTopicInput),
    );

  // --- Submit forms ---
  const desktopChatForm = document.getElementById("desktop-ai-assistant-form");
  const mobileChatForm = document.getElementById("mobile-ai-assistant-form");
  const desktopChatInput = document.getElementById(
    "desktop-ai-assistant-input",
  );
  const mobileAiAssistantInput = document.getElementById(
    "mobile-ai-assistant-input",
  );

  if (desktopChatForm) {
    desktopChatForm.addEventListener("submit", (event) => {
      event.preventDefault();
      sendChatMessage(desktopChatInput);
    });
  }
  if (mobileChatForm) {
    mobileChatForm.addEventListener("submit", (event) => {
      event.preventDefault();
      sendChatMessage(mobileAiAssistantInput);
    });
  }

  // --- Kebab / source-toggle menus (desktop + mobile) ---
  document.querySelectorAll(".source-toggle-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const menu = btn.nextElementSibling;
      document.querySelectorAll(".source-toggle-menu").forEach((m) => {
        if (m !== menu) m.classList.add("hidden");
      });
      if (menu) menu.classList.toggle("hidden");
    });
  });

  document.querySelectorAll(".source-toggle-option").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      toggleSourceMode();
    });
  });

  document.addEventListener("click", () => {
    document
      .querySelectorAll(".source-toggle-menu")
      .forEach((m) => m.classList.add("hidden"));
  });
});
