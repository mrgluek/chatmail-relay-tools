const BACKOFF_PERIOD_FOR_NOT_WORKING_RELAY: i64 = 60 * 60 * 24 * 7; // one week

/// Sorted relay list a profile can attempt to onboard on without the user choosing one.
const DEFAULT_RELAY_CANDIDATES: &[&str] = &[
    "chat.adminforge.de", // iroh relay 404s
    "chat.me.ke",
    "chat.nuvon.app",
    "chat.privatehill.org",
    "chat.tinydispatch.org",
    "chat.vim.wtf",
    "chatmail.au",
    "chatmail.cc",
    "chatmail.uk",
    "chtml.ca",
    "deltachat.me",
    "e2e.sus.fr",
    "e2ee.wang",
    "mailchat.pl",
    "nchrcht.la10cy.net",
    "nine.testrun.org",
    "sweetfern.net",
    "tarpit.fun",
];

