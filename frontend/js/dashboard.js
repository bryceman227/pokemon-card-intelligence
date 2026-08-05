class Dashboard {
    constructor() {
        this.initialized = false;
    }

    async initialize() {
        if (this.initialized) return;

        this.initialized = true;

        this.bindCard("quickSearchCard", "research");
        this.bindCard("collectionCard", "portfolio");
        this.bindCard("wishlistCard", "watchlist");
        this.bindCard("findsCard", "deals");

        await this.refreshStats();

        console.log("Dashboard Module Loaded");
    }

    bindCard(cardId, destinationView) {
        const card = document.getElementById(cardId);

        if (!card) return;

        card.addEventListener("click", () => {
            const navButton = document.querySelector(
                `.nav[data-view="${destinationView}"]`
            );

            if (navButton) {
                navButton.click();
            }
        });
    }

    async refreshStats() {
        try {
            const data = await api("/api/dashboard");

            const collection = document.getElementById(
                "dashboardCollectionValue"
            );

            const wishlist = document.getElementById(
                "dashboardWishlistValue"
            );

            const search = document.getElementById(
                "dashboardSearchValue"
            );

            if (collection) {
                collection.textContent =
                    `${data.holding_count} cards tracked`;
            }

            if (wishlist) {
                wishlist.textContent =
                    `${data.watchlist_count} cards watched`;
            }

            if (search) {
                search.textContent =
                    `${data.catalog_cards.toLocaleString()} cards searchable`;
            }
        } catch (error) {
            console.error("Dashboard statistics failed:", error);
        }

        await this.refreshTopFinds();
    }

    async refreshTopFinds() {
        const finds = document.getElementById(
            "dashboardFindsValue"
        );

        if (!finds) return;

        try {
            const data = await api("/api/deals");

            const count =
                data.summary?.candidates ??
                data.items?.length ??
                0;

            finds.textContent =
                count === 1
                    ? "1 saved opportunity"
                    : `${count} saved opportunities`;
        } catch (error) {
            finds.textContent = "Open deal scanner";
        }
    }
}

window.dashboard = new Dashboard();

document.addEventListener("DOMContentLoaded", () => {
    window.dashboard.initialize();
});
