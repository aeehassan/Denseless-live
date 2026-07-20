/**
 * Vanilla HTML/JS: If you are using plain HTML files, place this inside an auth.js 
 * file and link it via a <script> tag in your navigation bar or layout HTML file 
 * where your "Logout" button lives. Add an event listener to the button: 
 * document.getElementById('logout-btn').addEventListener('click', handleLogout);
 */

async function handleLogout() {
    try {
        // 1. Call the backend API
        const response = await fetch('http://your-api-url/auth/logout', {
            method: 'POST', // Use POST for state-changing actions
            headers: {
                'Content-Type': 'application/json',
                // Include your token if your backend requires it to identify the user
                'Authorization': `Bearer ${localStorage.getItem('access_token')}` 
            }
        });

        if (response.ok) {
            const data = await response.json();
            console.log(data.message); // "Logout successful. Proceed to redirect."

            // 2. Clear the JWT from client storage
            localStorage.removeItem('access_token');
            
            // 3. Redirect to the login page
            window.location.href = '/login';
        } else {
            console.error("Logout failed on the server.");
        }
    } catch (error) {
        console.error("Network error during logout:", error);
    }
}