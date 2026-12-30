{#- Override sort order to prefer looking at the most recent past first, workaround for https://github.com/Parallels/rq-dashboard/issues/123 -#}
function updateLinks() {
    document.querySelectorAll('td.failed a, td.narrow a').forEach(link => {
        const href = link.getAttribute('href');
        if (href.includes('/canceled/') || href.includes('/failed/') || href.includes('/finished/')) {
            const newHref = href.replace('/asc/', '/dsc/');
            link.setAttribute('href', newHref);
        }
    });
}

// Let a row with only a message (such as "No queues.") span the whole table, as RQ dashboard counts too few columns
function spanMessageRows() {
    document.querySelectorAll('tbody td[colspan]:only-child').forEach(cell => {
        const numColumns = cell.closest('table').querySelectorAll('thead th').length;
        // Only when needed, as changing the table while we observe it would call us again
        if (cell.colSpan !== numColumns) cell.colSpan = numColumns;
    });
}

// Function to check if the table is done loading
function checkTableAndUpdate(mutationsList, observer) {
    const loadingRow = document.querySelector('tbody tr');
    if (loadingRow && loadingRow.textContent.trim() !== 'Loading...') {
        updateLinks();
        spanMessageRows();
        observer.disconnect();  // Stop observing once the table is updated
    }
}

// Monitor the tbody for changes
const observer = new MutationObserver(checkTableAndUpdate);

// Start observing the tbody element for child list changes
const tbody = document.querySelector('tbody');
if (tbody) {  // the page of a single job has no table
    spanMessageRows();
    observer.observe(tbody, { childList: true, subtree: true });
}
