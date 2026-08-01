// State variables must be global so network functions can read/modify them
let activeCourseId = null;
let currentTopics = []; // NEW: Store the fetched topics
let activeTab = "all"; // NEW: Track the selected tab
// Track active polling intervals to prevent duplicate requests
const activePolls = {};
const userRole = document.body.dataset.userRole || "";

function showToast(message) {
  const toast = document.createElement("div");
  toast.className =
    "fixed bottom-4 right-4 flex items-center gap-sm bg-white text-gray-900 px-md py-sm rounded-lg shadow-lg z-[9999] font-body-sm border border-gray-200";

  toast.innerHTML = `
    <svg xmlns="http://www.w3.org/2000/svg" class="shrink-0" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"></path>
      <path d="M13.73 21a2 2 0 0 1-3.46 0"></path>
    </svg>
    <span></span>
  `;
  toast.querySelector("span").textContent = message;

  document.body.appendChild(toast);
  setTimeout(() => toast.remove(), 5000);
}

document.addEventListener("DOMContentLoaded", () => {
  // ── Theme toggle ──
  document.getElementById("theme-toggle")?.addEventListener("click", () => {
    const isDark = document.documentElement.classList.toggle("dark");
    localStorage.setItem("theme", isDark ? "dark" : "light");
  });

  const pendingToast = sessionStorage.getItem("toast_message");
  if (pendingToast) {
    showToast(pendingToast);
    sessionStorage.removeItem("toast_message");
  }

  // =========================================================================
  // COURSE SEARCH FILTER
  // =========================================================================
  const searchInput = document.getElementById("course-search-input");

  if (searchInput) {
    searchInput.addEventListener("input", (e) => {
      const searchTerm = e.target.value.toLowerCase().trim();
      const allCourseButtons = document.querySelectorAll(".course-btn");

      let isFirstMatch = true; // Flag to track the top result

      allCourseButtons.forEach((btn) => {
        const courseName = btn.getAttribute("data-course-name").toLowerCase();

        // 1. Always strip the forced hover state at the start of the loop
        btn.classList.remove("bg-surface-container-low");

        if (courseName.includes(searchTerm)) {
          // Show the matching button
          btn.classList.remove("hidden");
          btn.classList.add("flex");

          // 2. If there is active text and this is the first match, force the hover state
          if (searchTerm !== "" && isFirstMatch) {
            btn.classList.add("bg-surface-container-low");
            isFirstMatch = false; // Lock out the remaining matches
          }
        } else {
          // Hide the non-matching button
          btn.classList.remove("flex");
          btn.classList.add("hidden");
        }
      });
    });
  }

  // =========================================================================
  // UI MODAL TOGGLES
  // =========================================================================

  // --- Course Modal ---
  const courseModal = document.getElementById("create-course-modal");
  const addCourseBtn = document.getElementById("add-course-btn");
  const closeCourseXBtn = document.getElementById("close-course-modal-x-btn");
  const closeCourseCancelBtn = document.getElementById(
    "close-course-modal-cancel-btn",
  );

  function hideCourseModal() {
    if (courseModal) {
      courseModal.classList.add("hidden");
      courseModal.classList.remove("flex");
    }
  }

  if (addCourseBtn) {
    addCourseBtn.addEventListener("click", () => {
      courseModal.classList.remove("hidden");
      courseModal.classList.add("flex");
    });
  }
  if (closeCourseXBtn)
    closeCourseXBtn.addEventListener("click", hideCourseModal);
  if (closeCourseCancelBtn)
    closeCourseCancelBtn.addEventListener("click", hideCourseModal);

  // --- Topic Modal ---
  const topicModal = document.getElementById("create-topic-modal");
  const createTopicCard = document.getElementById("create-topic-card"); // The dashed card
  const uploadPdfBtn = document.getElementById("upload-pdf-btn"); // The top right button
  const closeTopicXBtn = document.getElementById("close-modal-x-btn");
  const closeTopicCancelBtn = document.getElementById("close-modal-cancel-btn");

  function showTopicModal() {
    // Only open if a course is selected!
    if (!activeCourseId) {
      alert("Please select a course from the left panel first.");
      return;
    }
    if (topicModal) {
      topicModal.classList.remove("hidden");
      topicModal.classList.add("flex");
    }
  }

  function hideTopicModal() {
    if (topicModal) {
      topicModal.classList.add("hidden");
      topicModal.classList.remove("flex");
    }
  }

  if (createTopicCard)
    createTopicCard.addEventListener("click", showTopicModal);
  if (uploadPdfBtn) uploadPdfBtn.addEventListener("click", showTopicModal);
  if (closeTopicXBtn) closeTopicXBtn.addEventListener("click", hideTopicModal);
  if (closeTopicCancelBtn)
    closeTopicCancelBtn.addEventListener("click", hideTopicModal);

  // =========================================================================
  // PDF UPLOAD UI FEEDBACK
  // =========================================================================
  const pdfUploadInput = document.getElementById("pdf-upload-input");
  const uploadStatusText = document.getElementById("upload-status-text");

  if (pdfUploadInput && uploadStatusText) {
    pdfUploadInput.addEventListener("change", (event) => {
      const selectedFile = event.target.files[0];

      if (selectedFile) {
        // Override the default text with the file name
        uploadStatusText.textContent = selectedFile.name;
        // Add primary color to make it visually clear that a file is attached
        uploadStatusText.classList.add("text-primary", "font-semibold");
      } else {
        // If the user opens the file dialog but clicks "Cancel", reset the UI
        uploadStatusText.innerHTML =
          'Drag & drop your PDF here or <span class="text-primary font-semibold">browse</span>';
        uploadStatusText.classList.remove("text-primary", "font-semibold");
      }
    });
  }

  // =========================================================================
  // TOPIC FILTER TABS
  // =========================================================================
  const tabAll = document.getElementById("tab-all");
  const tabStrong = document.getElementById("tab-strong");
  const tabWeak = document.getElementById("tab-weak");

  function updateTabUI(selectedTab) {
    activeTab = selectedTab;

    // 1. Reset all tabs to the inactive muted style
    [tabAll, tabStrong, tabWeak].forEach((tab) => {
      if (tab) {
        tab.className =
          "px-md py-sm font-label-caps text-label-caps text-on-surface-variant hover:text-on-surface transition-colors font-medium";
      }
    });

    // 2. Apply the active bold/primary style to the clicked tab
    const activeBtn = document.getElementById(`tab-${selectedTab}`);
    if (activeBtn) {
      activeBtn.className =
        "px-md py-sm font-label-caps text-label-caps text-primary border-b-2 border-primary transition-colors font-bold";
    }

    // 3. Re-render the list based on the new tab state
    renderTopics();
  }

  if (tabAll) tabAll.addEventListener("click", () => updateTabUI("all"));
  if (tabStrong)
    tabStrong.addEventListener("click", () => updateTabUI("strong"));
  if (tabWeak) tabWeak.addEventListener("click", () => updateTabUI("weak"));

  // =========================================================================
  // HYBRID SSR: FETCHING TOPICS WHEN A COURSE IS CLICKED
  // =========================================================================
  const courseButtons = document.querySelectorAll(".course-btn");
  const topicList = document.getElementById("topic-performance-list");
  const activeCourseBreadcrumb = document.getElementById(
    "active-course-breadcrumb",
  );

  // ===== Mobile responsive panel switching =====

  const MOBILE_BREAKPOINT = 768; // Tailwind's `md` breakpoint

  const coursePanel = document.getElementById("course-selection-panel");
  const topicPanel = document.getElementById("topic-library-panel");
  const topicHeader = topicPanel.querySelector("header");
  const headerTitleWrap = topicHeader.querySelector("div"); // wraps breadcrumb + h1

  function isMobile() {
    return window.innerWidth < MOBILE_BREAKPOINT;
  }

  // --- 1. Create the back button dynamically ---
  const backBtn = document.createElement("button");
  backBtn.id = "mobile-back-btn";
  backBtn.type = "button";
  backBtn.className =
    "md:hidden hidden items-center justify-center p-xs -ml-1 mr-xs rounded-full hover:bg-surface-container-low text-on-background shrink-0";
  backBtn.innerHTML = `<span class="material-symbols-outlined">arrow_back</span>`;

  // Wrap the back button + existing title block in a row so they sit inline on mobile
  const mobileHeaderRow = document.createElement("div");
  mobileHeaderRow.className = "flex items-center w-full md:contents";
  // md:contents makes the wrapper "disappear" on desktop so your original md:flex-row layout is untouched

  topicHeader.insertBefore(mobileHeaderRow, headerTitleWrap);
  mobileHeaderRow.appendChild(backBtn);
  mobileHeaderRow.appendChild(headerTitleWrap);

  // --- 2. Helpers to switch views on mobile ---
  function showTopicsView() {
    if (!isMobile()) return;
    coursePanel.classList.add("hidden");
    topicPanel.classList.remove("hidden");
    backBtn.classList.remove("hidden");
    backBtn.classList.add("flex");
  }

  function showCoursesView() {
    if (!isMobile()) return;
    topicPanel.classList.add("hidden");
    coursePanel.classList.remove("hidden");
    backBtn.classList.add("hidden");
    backBtn.classList.remove("flex");
  }

  // --- 3. Reset forced classes when resizing across the breakpoint ---
  function handleResize() {
    if (!isMobile()) {
      coursePanel.classList.remove("hidden");
      topicPanel.classList.remove("hidden");
      backBtn.classList.add("hidden");
      backBtn.classList.remove("flex");
    } else {
      // On mobile with no course selected yet, default to showing the list
      if (!activeCourseId) {
        showCoursesView();
      }
    }
  }
  window.addEventListener("resize", handleResize);

  // --- 4. Wire up back button ---
  backBtn.addEventListener("click", () => {
    showCoursesView();
  });

  const breadcrumbLibraryLink = document.getElementById(
    "breadcrumb-library-link",
  );
  breadcrumbLibraryLink.addEventListener("click", () => {
    showCoursesView();
  });

  // --- 5. Initialize on load: mobile starts on the courses list, topics hidden ---
  if (isMobile()) {
    topicPanel.classList.add("hidden");
  }

  // --- 6. Hook into your existing course click handler ---
  courseButtons.forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      // 1. Reset all buttons to unselected state
      courseButtons.forEach((b) => {
        b.classList.remove("selected");
        b.querySelector(".chevron-icon").classList.add("hidden");
        b.querySelector(".chevron-icon").classList.remove("text-primary");
        const title = b.querySelector(".course-title");
        title.classList.remove("font-semibold");
        const count = b.querySelector(".course-topic-count");
        if (count) {
          count.classList.remove("text-primary");
          count.classList.add("text-on-surface-variant");
        }
      });

      // Apply selected state to the clicked button
      btn.classList.add("selected");

      const chevron = btn.querySelector(".chevron-icon");
      chevron.classList.remove("hidden");
      chevron.classList.add("text-primary");

      const title = btn.querySelector(".course-title");
      title.classList.add("font-semibold");

      const count = btn.querySelector(".course-topic-count");
      if (count) {
        count.classList.remove("text-on-surface-variant");
        count.classList.add("text-primary");
      }

      // 2. Extract Data
      activeCourseId = btn.getAttribute("data-course-id");
      const courseName = btn.getAttribute("data-course-name");
      if (activeCourseBreadcrumb)
        activeCourseBreadcrumb.textContent = courseName;

      // >>> Switch to topics view on mobile <
      showTopicsView();

      // 3. Fetch Topics from Backend
      topicList.innerHTML =
        '<div class="p-md text-center">Loading topics...</div>';

      try {
        const response = await fetch(
          `/library/courses/${activeCourseId}/topics`,
        );
        if (response.ok) {
          const data = await response.json();
          currentTopics = data.topics;
          renderTopics();
        } else {
          topicList.innerHTML =
            '<div class="p-md text-center text-error">Failed to load topics.</div>';
        }
      } catch (err) {
        console.error("Network error:", err);
        topicList.innerHTML =
          '<div class="p-md text-center text-error">Network error.</div>';
      }
    });
  });

  // Calls /study for a given course+topic, and navigates the browser to the
  // real workspace page on success. Handles the "notes not ready" and
  // "topic not found/still processing" cases with a friendly message instead
  // of dumping raw JSON in the browser.
  async function goToStudyWorkspace(courseId, topicId) {
    try {
      const res = await fetch(
        `/library/courses/${courseId}/topics/${topicId}/study`,
        {
          method: "GET",
          credentials: "same-origin",
        },
      );

      if (res.ok) {
        const data = await res.json(); // SuccessResponse
        window.location.href = data.data.workspace_url;
        return;
      }

      if (res.status === 400) {
        const body = await res.json().catch(() => ({}));
        alert(body.detail || "Please generate AI notes for this topic first.");
        return;
      }

      if (res.status === 404) {
        alert(
          "This topic isn't available right now — it may still be processing.",
        );
        return;
      }

      console.error("Failed to open study workspace. Status:", res.status);
      alert("Something went wrong opening this topic. Please try again.");
    } catch (err) {
      console.error("Network error opening study workspace:", err);
      alert("Unable to reach the server. Please check your connection.");
    }
  }

  function renderTopics() {
    const topicList = document.getElementById("topic-performance-list");
    topicList.innerHTML = "";

    // Temporary Mock Logic: Since the DB doesn't support Strong/Weak yet,
    // we force an empty array if the user selects anything other than 'all'.
    const filteredTopics = activeTab === "all" ? currentTopics : [];

    if (!filteredTopics || filteredTopics.length === 0) {
      let emptyMessage =
        activeTab === "all"
          ? "No topics found for this course."
          : `No ${activeTab} topics identified yet. Keep studying!`;

      topicList.innerHTML = `<div class="text-center py-lg font-body-sm text-on-surface-variant">${emptyMessage}</div>`;
      return;
    }

    filteredTopics.forEach((topic) => {
      const card = document.createElement("div");
      card.className =
        "flex items-center justify-between p-md bg-surface-container-lowest border border-outline-variant rounded-xl hover:shadow-sm transition-shadow group";

      let statusBadge = "";
      let isGenerating =
        localStorage.getItem("generating_" + topic.id) === "true";

      // 1. Highest Priority: Is a background task actively running?
      if (isGenerating) {
        statusBadge = `
                <div class="flex items-center gap-xs text-on-surface-variant">
                  <span class="material-symbols-outlined text-[18px]">hourglass_empty</span>
                  <button class="text-primary font-label-caps text-label-caps opacity-50 cursor-not-allowed" disabled>Generating...</button>
                </div>`;

        // Keep polling alive if the user refreshed the page
        startPolling(activeCourseId, topic.id);

        // 2. Second Priority: Are there notes ready in the database?
      } else if (topic.has_condensed_notes) {
        // NEW: Added 'workspace-link-btn', 'cursor-pointer', and 'hover:opacity-80'
        statusBadge = `
                <div class="workspace-link-btn flex items-center gap-xs text-tertiary cursor-pointer hover:opacity-80 transition-opacity">
                  <span class="material-symbols-outlined text-[18px]">check_circle</span>
                  <span class="font-label-caps text-label-caps hover:underline">AI Notes Ready</span>
                </div>`;

        // 3. Fallback: No notes, no active task.
      } else {
        statusBadge = `
                <div class="flex items-center gap-xs text-on-surface-variant">
                  <span class="material-symbols-outlined text-[18px]">radio_button_unchecked</span>
                  <button class="generate-btn text-primary font-label-caps text-label-caps hover:underline" data-topic-id="${topic.id}">Generate Notes</button>
                </div>`;
      }

      card.innerHTML = `
              <div class="flex items-center gap-md flex-grow">
                <div>
                  <h3 class="font-body-lg text-body-lg font-semibold text-on-background">${topic.title}</h3>
                </div>
              </div>
              <div class="flex items-center gap-sm shrink-0 relative">
                ${statusBadge}
                
                <!-- NEW: Kebab Menu Button -->
                <button class="topic-options-btn p-xs rounded-full hover:bg-surface-container transition-colors text-on-surface-variant flex items-center justify-center">
                  <span class="material-symbols-outlined text-[20px]">more_vert</span>
                </button>

                <!-- NEW: Floating Dropdown Menu -->
                <div class="topic-dropdown hidden absolute right-0 top-full mt-xs w-48 bg-surface-container-lowest border border-outline-variant rounded-lg shadow-lg z-50 flex-col py-xs">
                  <button class="regenerate-btn px-md py-sm text-left font-body-sm text-body-sm text-on-surface hover:bg-surface-container-low transition-colors w-full flex items-center gap-sm">
                    <span class="material-symbols-outlined text-[18px]">refresh</span> Regenerate
                  </button>
                  <button class="delete-btn px-md py-sm text-left font-body-sm text-body-sm text-error hover:bg-error/10 transition-colors w-full flex items-center gap-sm">
                    <span class="material-symbols-outlined text-[18px]">delete</span> Delete
                  </button>
                </div>
              </div>
            `;

      // 1. Primary Card Click (Workspace Fetch / Redirect)
      // 1. Badge Click (Workspace Fetch / Redirect)
      // 1. Badge Click (Direct Endpoint Navigation)
      if (topic.has_condensed_notes) {
        const readyBadge = card.querySelector(".workspace-link-btn");

        if (readyBadge) {
          readyBadge.addEventListener("click", (e) => {
            e.stopPropagation(); // Prevent bubbling
            if (userRole === "tester" && !topic.pretest_completed) {
              showToast(
                "Take a quick quiz on this topic first — it helps the AI teach you better once you start studying.",
              );
            } else {
              goToStudyWorkspace(activeCourseId, topic.id);
            }
          });
        }
      } else {
        // THIS IS WHERE IT IS CHECKED AND CALLED:
        // If notes aren't ready, bind the first-time generation button
        const genBtn = card.querySelector(".generate-btn");

        if (genBtn) {
          genBtn.addEventListener("click", (e) => {
            e.stopPropagation();

            // DEBUGGING TEST: Add this console log!
            console.log("Generate button clicked for topic:", topic.id);

            generateCondensedNotes(activeCourseId, topic.id, genBtn);
          });
        }
      }

      // 2. Dropdown Menu Toggle
      const optionsBtn = card.querySelector(".topic-options-btn");
      const dropdown = card.querySelector(".topic-dropdown");

      if (optionsBtn && dropdown) {
        optionsBtn.addEventListener("click", (e) => {
          e.stopPropagation(); // Prevent redirect

          // Close all other open dropdowns first for a clean UI
          document.querySelectorAll(".topic-dropdown").forEach((drop) => {
            if (drop !== dropdown) drop.classList.add("hidden");
          });

          dropdown.classList.toggle("hidden");
          dropdown.classList.toggle("flex");
        });
      }

      // 3. Delete Action
      const deleteBtn = card.querySelector(".delete-btn");
      if (deleteBtn) {
        deleteBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          dropdown.classList.add("hidden"); // Hide menu
          deleteTopic(activeCourseId, topic.id);
        });
      }

      // 4. Regenerate Action
      const regenerateBtn = card.querySelector(".regenerate-btn");
      if (regenerateBtn) {
        regenerateBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          dropdown.classList.add("hidden"); // Hide menu
          regenerateNotes(activeCourseId, topic.id);
        });
      }
      topicList.appendChild(card);
    });
  }

  // =========================================================================
  // CREATING A COURSE
  // =========================================================================
  const submitCreateCourseBtn = document.getElementById(
    "submit-create-course-btn",
  );
  if (submitCreateCourseBtn) {
    submitCreateCourseBtn.addEventListener("click", async () => {
      const courseNameInput = document
        .getElementById("new-course-name")
        .value.trim();
      const subjectCodeInput = document
        .getElementById("new-course-subject")
        .value.trim();

      // Validation: Course Name is strictly required
      if (!courseNameInput) {
        alert("Course Name is required.");
        return;
      }

      // Apply Conditional Formatting
      const finalCourseName = subjectCodeInput
        ? `${subjectCodeInput}: ${courseNameInput}`
        : courseNameInput;

      const courseId = crypto.randomUUID(); // Idempotency Key
      submitCreateCourseBtn.disabled = true;

      try {
        const response = await fetch("/library/courses", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          // Send the newly formatted string to the backend as 'name'
          body: JSON.stringify({ id: courseId, name: finalCourseName }),
        });

        if (response.ok) {
          window.location.reload();
        } else if (response.status === 403) {
          showToast("Testers are limited to 1 course.");
          submitCreateCourseBtn.disabled = false;
        } else {
          const body = await response.json().catch(() => ({}));
          showToast(
            body.detail || "Failed to create course. Please try again.",
          );
          submitCreateCourseBtn.disabled = false;
        }
      } catch (error) {
        console.error("Network error, safe to retry:", error);
        submitCreateCourseBtn.disabled = false;
      }
    });
  }

  // =========================================================================
  // CREATING A TOPIC (PDF UPLOAD)
  // =========================================================================
  const submitCreateTopicBtn = document.getElementById(
    "submit-create-topic-btn",
  );
  if (submitCreateTopicBtn) {
    submitCreateTopicBtn.addEventListener("click", async () => {
      if (!activeCourseId) {
        alert("Please select a course from the left panel first.");
        return;
      }

      const titleInput = document.getElementById("new-topic-name").value.trim();
      const fileInput = document.getElementById("pdf-upload-input");
      const pdfFile = fileInput.files[0];

      if (!titleInput || !pdfFile) {
        alert("Please provide a topic title and select a PDF.");
        return;
      }

      const topicId = crypto.randomUUID(); // Idempotency Key
      submitCreateTopicBtn.innerText = "Uploading... (Do not close window)";
      submitCreateTopicBtn.disabled = true;

      const formData = new FormData();
      formData.append("topic_id", topicId);
      formData.append("title", titleInput);
      formData.append("file", pdfFile);

      try {
        const response = await fetch(
          `/library/courses/${activeCourseId}/topics`,
          {
            method: "POST",
            body: formData, // Browser sets Content-Type automatically
          },
        );

        if (response.ok) {
          // Refresh the specific course's topics to show the new one
          document
            .querySelector(`[data-course-id="${activeCourseId}"]`)
            .click();

          showToast("Topic created successfully!"); // NEW — right before the modal closes

          document.getElementById("create-topic-modal").classList.add("hidden");
          document
            .getElementById("create-topic-modal")
            .classList.remove("flex");

          // Reset inputs
          document.getElementById("new-topic-name").value = "";
          fileInput.value = "";
          submitCreateTopicBtn.innerText = "Create Topic";
          submitCreateTopicBtn.disabled = false;

          // Reset inputs
          document.getElementById("new-topic-name").value = "";
          fileInput.value = "";

          const statusText = document.getElementById("upload-status-text");
          if (statusText) {
            statusText.innerHTML =
              'Drag & drop your PDF here or <span class="text-primary font-semibold">browse</span>';
            statusText.classList.remove("text-primary", "font-semibold");
          }

          submitCreateTopicBtn.innerText = "Create Topic";
          submitCreateTopicBtn.disabled = false;
        } else {
          const err = await response.json();
          alert("Upload failed: " + err.detail);
          submitCreateTopicBtn.innerText = "Create Topic";
          submitCreateTopicBtn.disabled = false;
        }
      } catch (error) {
        console.error("Network error during upload.", error);
        submitCreateTopicBtn.innerText = "Retry Upload";
        submitCreateTopicBtn.disabled = false;
      }
    });
  }
  // =========================================================================
  // COURSE DROPDOWN & DELETE LOGIC
  // =========================================================================

  // 1. Toggle Course Dropdown
  document.querySelectorAll(".course-options-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation(); // Prevent redirect

      // Go up to the parent row, then find its specific dropdown
      const parentRow = btn.closest(".course-btn");
      const dropdown = parentRow.querySelector(".course-dropdown");

      // Close all other course dropdowns first
      document.querySelectorAll(".course-dropdown").forEach((drop) => {
        if (drop !== dropdown) {
          drop.classList.add("hidden");
          drop.classList.remove("flex");
        }
      });

      // Toggle this specific dropdown
      dropdown.classList.toggle("hidden");
      dropdown.classList.toggle("flex");
    });
  });

  // 2. Delete Course Action
  document.querySelectorAll(".delete-course-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      btn.closest(".course-dropdown").classList.add("hidden");

      const courseId = btn.getAttribute("data-course-id");
      deleteCourse(courseId);
    });
  });
  // =========================================================================
  // GLOBAL CLICK LISTENER (CLOSE ALL DROPDOWNS)
  // =========================================================================
  document.addEventListener("click", () => {
    // Close Topic Dropdowns
    document.querySelectorAll(".topic-dropdown").forEach((d) => {
      d.classList.add("hidden");
      d.classList.remove("flex");
    });

    // Close Course Dropdowns
    document.querySelectorAll(".course-dropdown").forEach((d) => {
      d.classList.add("hidden");
      d.classList.remove("flex");
    });
  });
});

// =========================================================================
// BACKGROUND POLLING
// =========================================================================
function startPolling(courseId, topicId) {
  if (activePolls[topicId]) return;

  let attempts = 0;
  const maxAttempts = 45; // 3 attempts = 1 minute (1 interval/attempt is 20s) — 45 attempts = 15 min timeout

  activePolls[topicId] = setInterval(async () => {
    attempts++;

    // If it takes longer than 10 minutes, assume failure and kill the loop
    if (attempts > maxAttempts) {
      clearInterval(activePolls[topicId]);
      delete activePolls[topicId];
      localStorage.removeItem("generating_" + topicId);
      alert("The AI generation took too long or failed. Please try again.");

      if (activeCourseId === courseId) {
        document.querySelector(`[data-course-id="${courseId}"]`).click();
      }
      return;
    }

    try {
      const response = await fetch(`/library/courses/${courseId}/topics`, {
        method: "GET",
        credentials: "same-origin",
      });

      if (response.status === 401) {
        clearInterval(activePolls[topicId]);
        window.location.href = "/auth/login";
        return;
      }
      if (response.ok) {
        const data = await response.json();
        const topic = data.topics.find((t) => t.id === topicId);

        if (topic && topic.has_condensed_notes) {
          clearInterval(activePolls[topicId]);
          delete activePolls[topicId];
          localStorage.removeItem("generating_" + topicId);

          if (activeCourseId === courseId) {
            document.querySelector(`[data-course-id="${courseId}"]`).click();
          }
          return; // NEW
        }

        // NEW — react to failure instantly instead of waiting out maxAttempts
        if (topic && topic.condensed_notes_status === "failed") {
          clearInterval(activePolls[topicId]);
          delete activePolls[topicId];
          localStorage.removeItem("generating_" + topicId);

          showToast(
            "The AI is currently experiencing heavy traffic. Please try generating your notes again.",
          );

          if (activeCourseId === courseId) {
            document.querySelector(`[data-course-id="${courseId}"]`).click();
          }
        }
      }
    } catch (e) {
      console.error("Polling network error. Will retry in 20s.", e);
    }
  }, 20000); // 20 seconds
}
// =========================================================================
// COURSE MANAGEMENT
// =========================================================================
async function deleteCourse(courseId) {
  if (
    !confirm(
      "Are you sure you want to delete this course and ALL of its topics? This action cannot be undone.",
    )
  )
    return;

  try {
    const response = await fetch(`/library/courses/${courseId}`, {
      method: "DELETE",
    });

    if (response.ok) {
      // Because courses are SSR, reloading the page is the cleanest way
      // to wipe the state, remove the element, and reset the UI.
      sessionStorage.setItem("toast_message", "Course deleted successfully!");
      window.location.reload();
    } else {
      const data = await response.json();
      alert("Failed to delete course: " + data.detail);
    }
  } catch (error) {
    console.error("Network error during course deletion:", error);
    alert("Network error. Please try again.");
  }
}
// =========================================================================
// AI NOTES GENERATION
// =========================================================================
async function generateCondensedNotes(courseId, topicId, buttonElement) {
  // 1. Instantly update UI
  buttonElement.disabled = true;
  buttonElement.innerText = "Generating...";
  buttonElement.classList.remove("hover:underline");
  buttonElement.classList.add("opacity-50", "cursor-not-allowed");

  // 2. Lock it into the browser's persistent memory
  localStorage.setItem("generating_" + topicId, "true");

  try {
    const response = await fetch(
      `/library/courses/${courseId}/topics/${topicId}/generate-notes`,
      {
        method: "POST",
      },
    );

    if (response.ok) {
      // Success: Start polling the database and refresh the UI to apply the lock
      startPolling(courseId, topicId);
      document.querySelector(`[data-course-id="${courseId}"]`).click();
    } else {
      // Failed: Unlock persistent memory
      localStorage.removeItem("generating_" + topicId);

      const data = await response.json();
      console.error("Failed:", data.detail);
      alert("Generation failed: " + data.detail);

      buttonElement.disabled = false;
      buttonElement.innerText = "Generate Notes";
      buttonElement.classList.add("hover:underline");
      buttonElement.classList.remove("opacity-50", "cursor-not-allowed");
    }
  } catch (error) {
    // Failed: Unlock persistent memory
    localStorage.removeItem("generating_" + topicId);
    console.error("Network error:", error);

    buttonElement.disabled = false;
    buttonElement.innerText = "Generate Notes";
    buttonElement.classList.add("hover:underline");
    buttonElement.classList.remove("opacity-50", "cursor-not-allowed");
  }
}

// =========================================================================
// TOPIC MANAGEMENT (DELETE & REGENERATE)
// =========================================================================

async function deleteTopic(courseId, topicId) {
  if (
    !confirm(
      "Are you sure you want to delete this topic and all its notes? This cannot be undone.",
    )
  )
    return;

  try {
    const response = await fetch(
      `/library/courses/${courseId}/topics/${topicId}`,
      {
        method: "DELETE",
      },
    );

    if (response.ok) {
      // Trigger a UI refresh to remove the card from the list
      document.querySelector(`[data-course-id="${courseId}"]`).click();
      showToast("Topic deleted successfully!");
    } else {
      const data = await response.json();
      alert("Failed to delete topic: " + data.detail);
    }
  } catch (error) {
    console.error("Network error during deletion:", error);
    alert("Network error. Please try again.");
  }
}

async function regenerateNotes(courseId, topicId) {
  // 1. Lock UI state so the user sees the "Generating..." hourglass
  localStorage.setItem("generating_" + topicId, "true");
  // Immediately refresh the UI to show the locked state
  document.querySelector(`[data-course-id="${courseId}"]`).click();

  try {
    const response = await fetch(
      `/library/courses/${courseId}/topics/${topicId}/regenerate-notes`,
      {
        method: "POST",
      },
    );

    if (response.ok) {
      // Start polling just like the original generation!
      startPolling(courseId, topicId);
    } else {
      // Revert state on failure
      localStorage.removeItem("generating_" + topicId);
      document.querySelector(`[data-course-id="${courseId}"]`).click();

      const data = await response.json();
      alert("Regeneration failed: " + data.detail);
    }
  } catch (error) {
    localStorage.removeItem("generating_" + topicId);
    document.querySelector(`[data-course-id="${courseId}"]`).click();
    console.error("Network error during regeneration:", error);
    alert("Network error. Please try again.");
  }
}
