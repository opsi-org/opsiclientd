# Keep login products cached

## Goal and scope

When `clientconfig.smart_cache` is active, prefer retaining cached products
with a login script and run user-login actions exclusively from the existing
product cache. If a required login-script product is unavailable in the cache,
stop the event and log an error instead of mounting the depot.

The Product field used by the current user-login implementation is
`userLoginScript`. An empty or absent `userLoginScript` does not qualify a product.
A product can have both a setup script and a user-login script.

All changes in this specification are conditional on smart cache being active.
When it is inactive, cache cleanup and user-login processing must retain their
existing behavior, including existing event configuration and depot mounting.
This feature does not enable user-login events or change which products are
selected for login processing.

## Current behavior

- `Config.getFromService` reads `clientconfig.smart_cache` and calls
  `setSmartCacheActive`, which configures other events but does not currently
  configure the user-login event or expose an explicit active-mode flag.
- `ProductCacheService._freeProductCacheSpace` protects needed products by base
  product ID and deletes other cache directories oldest first, using the
  package content file's modification time. It is used both to trim to the
  soft target and to satisfy hard space limits.
- `processUserLoginActions` selects localboot products with a nonempty
  `userLoginScript` whose product and package versions match a ProductOnDepot
  for the assigned depot. It passes those products to `runActions`; it does not
  currently verify that they are cached. `runActions` selects the depot and may
  mount it while preparing the action processor and launching actions.
- Product caching is currently driven by action requests, not by the mere
  presence of a login script. Cache state is reset at the start of a caching
  run, so that state alone is not a durable inventory of all retained products.

## Requirements

### Smart-cache mode

- Make the effective smart-cache state available to cleanup and login
  processing, including after configuration changes. Do not infer the mode
  solely from an event's `use_cached_products` setting: other modes can use
  cached products too. Persist the last `clientconfig.smart_cache` value in the
  state file so it is available after a restart.
- Apply the new rules only while smart cache is active. Preserve existing
  configuration behavior and non-smart-cache paths.

### Cache cleanup

- For automatic cleanup in smart-cache mode, classify cached product versions
  using the corresponding Product's `userLoginScript`. Needed products,
  including the action processor and their existing base-ID handling, remain
  protected as before.
- Among otherwise deletable directories, delete products without a login
  script before products with one. Within each class retain the existing
  oldest-first ordering. This priority applies both to soft-target trimming
  and to cleanup for the maximum cache size or minimum free disk space.
- Login-script products are prioritized, not permanently pinned. If necessary,
  they may be evicted after other eligible products to meet a limit; the
  existing soft-target, hard-limit, and insufficient-space semantics remain
  intact. Explicit cache clearing remains unchanged.
- Resolve classification for the actual cached product version, including
  variant directory names handled by the existing base-product logic. Retain
  or obtain sufficient metadata across caching runs and restarts; do not treat
  the resettable current-run state as a complete cache inventory. If the
  classification cannot be determined reliably, log the reason and do not
  silently treat the product as a non-login product or delete it on that basis.
- This feature changes retention, not the set of products scheduled for
  download: it does not proactively cache every login-script product.

### User-login processing

- In smart-cache mode, route login action execution and any action-processor
  update through the existing local product cache. No part of this event,
  including the action-processor starter, may mount a remote depot or fall back
  to it. Do not initiate product downloads as part of the login event.
- Select the login products using the existing Product and ProductOnDepot
  rules, independent of pending setup actions. Before starting the action
  processor, verify that **all** selected products are available and complete
  in the local cache for the selected product and package versions, including
  their login scripts. A directory alone or an incomplete, failed, stale, or
  missing cache entry is not sufficient. Account for cache changes between
  validation and use so cleanup cannot remove a required product mid-event.
- If any required product is unavailable, stop login-action processing before
  executing any login scripts. Log an error identifying the missing or
  unusable product IDs and the reason; do not mount the depot or silently run
  only the cached subset. Release any event resources normally.
- If there are no applicable login scripts, retain the existing no-op behavior.
  If the local action processor or required local update files cannot be used,
  report the failure without falling back to a depot mount.
- Product metadata and service connectivity continue to follow the existing
  event's configuration. This feature does not promise offline config-service
  access or modify config-cache synchronization.

## Acceptance tests

1. With smart cache active, a newer ordinary cached product is evicted before
   an older login-script product; products with empty scripts are ordinary.
   Verify oldest-first order within each class and protection of needed base
   IDs, including variant directories.
2. Exercise both soft-target trimming and hard-limit cleanup. Verify that a
   login product can be evicted when necessary, hard limits are respected, and
   insufficient space still produces the existing failure behavior.
3. Verify classification after a new caching run and a restart, with multiple
   product versions and unavailable metadata. Unknown classification must not
   cause silent eviction as an ordinary product.
4. With smart cache active and all applicable login products cached, verify
   that login actions and any action-processor update use local paths and that
   neither opsiclientd nor the starter mounts a remote depot.
5. For a missing, incomplete, failed, wrong-version, or missing-script cache
   entry, verify an error naming the affected product, no action-processor
   launch, no partial login execution, and no remote depot mount. Cover
   multiple products and concurrent cleanup.
6. Verify that no applicable login scripts is a no-op, that an unavailable
   action processor fails without a depot fallback, and that login does not
   trigger downloads.
7. With smart cache inactive, verify unchanged age-based cleanup and existing
   login/depot behavior, including an event configured to use cached products.
