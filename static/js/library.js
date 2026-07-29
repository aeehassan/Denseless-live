document.addEventListener("DOMContentLoaded", () => {
  // State to track what is currently selected
  let activeCourseId = null;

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
  // HYBRID SSR: FETCHING TOPICS WHEN A COURSE IS CLICKED
  // =========================================================================
  const courseButtons = document.querySelectorAll(".course-btn");
  const topicList = document.getElementById("topic-performance-list");
  const activeCourseBreadcrumb = document.getElementById(
    "active-course-breadcrumb",
  );

  courseButtons.forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      // 1. UI Updates: Highlight selected course
      courseButtons.forEach((b) => {
        b.classList.remove("bg-primary-fixed", "border-primary-fixed-dim");
        b.querySelector(".chevron-icon").classList.add("hidden");
      });
      btn.classList.add("bg-primary-fixed", "border-primary-fixed-dim");
      btn.querySelector(".chevron-icon").classList.remove("hidden");

      // 2. Extract Data
      activeCourseId = btn.getAttribute("data-course-id");
      const courseName = btn.getAttribute("data-course-name");
      if (activeCourseBreadcrumb)
        activeCourseBreadcrumb.textContent = courseName;

      // 3. Fetch Topics from Backend
      topicList.innerHTML =
        '<div class="p-md text-center">Loading topics...</div>';

      try {
        // Cookies are sent automatically; no Authorization header needed!
        const response = await fetch(
          `/library/courses/${activeCourseId}/topics`,
        );
        if (response.ok) {
          const data = await response.json();
          renderTopics(data.topics); // Function defined below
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

  function renderTopics(topics) {
    topicList.innerHTML = "";
    if (!topics || topics.length === 0) {
      topicList.innerHTML = `<div class="text-center py-lg font-body-sm text-on-surface-variant">No topics found for this course.</div>`;
      return;
    }

    topics.forEach((topic) => {
      const card = document.createElement("div");
      card.className =
        "flex items-center justify-between p-md bg-surface-container-lowest border border-outline-variant rounded-xl hover:shadow-sm transition-shadow group cursor-pointer";

      // Pending State UI Logic
      let statusBadge = "";
      if (topic.status === "active") {
        statusBadge = `
                <div class="flex items-center gap-xs text-tertiary">
                    <span class="material-symbols-outlined text-[18px]">check_circle</span>
                    <span class="font-label-caps text-label-caps">Notes Ready</span>
                </div>`;
      } else {
        statusBadge = `
                <div class="flex items-center gap-xs text-on-surface-variant">
                    <span class="material-symbols-outlined text-[18px]">hourglass_empty</span>
                    <span class="font-label-caps text-label-caps">Processing...</span>
                </div>`;
      }

      card.innerHTML = `
              <div class="flex items-center gap-md">
                <div>
                  <h3 class="font-body-lg text-body-lg font-semibold text-on-background">${topic.title}</h3>
                </div>
              </div>
              <div class="flex items-center gap-sm shrink-0">
                ${statusBadge}
                <span class="material-symbols-outlined text-on-surface-variant">chevron_right</span>
              </div>
            `;

      if (topic.status === "active") {
        card.addEventListener("click", () => {
          window.location.href = `/library/courses/${activeCourseId}/topics/${topic.id}/study`;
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
        } else {
          console.error("Failed to create course");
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
          document.getElementById("create-topic-modal").classList.add("hidden");
          document
            .getElementById("create-topic-modal")
            .classList.remove("flex");

          // Reset inputs
          document.getElementById("new-topic-name").value = "";
          fileInput.value = "";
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
});
