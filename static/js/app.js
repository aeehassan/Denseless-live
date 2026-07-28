document.addEventListener("DOMContentLoaded", () => {
  // ==========================================
  // 1. DESKTOP SIDEBAR TOGGLE (with persistence)
  // ==========================================
  const sidebarToggle = document.getElementById("sidebar-toggle");
  const desktopSidebar = document.getElementById("desktop-sidebar");

  if (sidebarToggle && desktopSidebar) {
    const isCollapsed = localStorage.getItem("sidebarCollapsed") === "true";

    if (isCollapsed) {
      desktopSidebar.classList.add("sidebar-collapsed");
      const icon = sidebarToggle.querySelector(".material-symbols-outlined");
      if (icon) {
        icon.textContent = "chevron_right";
      }
    }

    sidebarToggle.addEventListener("click", () => {
      const willBeCollapsed =
        desktopSidebar.classList.toggle("sidebar-collapsed");
      localStorage.setItem("sidebarCollapsed", willBeCollapsed);

      const icon = sidebarToggle.querySelector(".material-symbols-outlined");
      if (icon) {
        icon.textContent = willBeCollapsed ? "chevron_right" : "chevron_left";
      }
    });
  }

  // ==========================================
  // 2. MOBILE DRAWER TOGGLE
  // ==========================================
  const mobileMenuTrigger = document.getElementById("mobile-menu-trigger");
  const mobileDrawer = document.getElementById("mobile-drawer");
  const mobileDrawerClose = document.getElementById("mobile-drawer-close");
  const mobileDrawerOverlay = document.getElementById("mobile-drawer-overlay");

  function openMobileDrawer() {
    if (mobileDrawer) mobileDrawer.classList.add("open");
    if (mobileDrawerOverlay) mobileDrawerOverlay.classList.add("open");
    document.body.style.overflow = "hidden";
  }

  function closeMobileDrawer() {
    if (mobileDrawer) mobileDrawer.classList.remove("open");
    if (mobileDrawerOverlay) mobileDrawerOverlay.classList.remove("open");
    document.body.style.overflow = "";
  }

  if (mobileMenuTrigger)
    mobileMenuTrigger.addEventListener("click", openMobileDrawer);
  if (mobileDrawerClose)
    mobileDrawerClose.addEventListener("click", closeMobileDrawer);
  if (mobileDrawerOverlay)
    mobileDrawerOverlay.addEventListener("click", closeMobileDrawer);

  // ==========================================
  // 3. LOGOUT HANDLER
  // ==========================================
  const logoutBtns = document.querySelectorAll(".logout-btn");

  logoutBtns.forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.preventDefault();
      try {
        const response = await fetch("/auth/logout", { method: "POST" });
        if (response.ok) {
          window.location.href = "/auth/login";
        } else {
          console.error("Logout failed on the server.");
        }
      } catch (error) {
        console.error("Network error during logout:", error);
      }
    });
  });
});
