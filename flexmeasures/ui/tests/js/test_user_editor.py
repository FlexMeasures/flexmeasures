"""Browser checks for what the user editor submits, so that a role the editor does not offer is not sent as null."""


def test_a_role_the_editor_does_not_offer_keeps_its_id(assert_js):
    """An unchanged admin role round-trips by its ID, and is never sent as null."""
    assert_js("""
        import { roleIdsForRoleNames } from "/js/user-editor.js";
        const roleIds = {"account-member": 1, "account-admin": 2, "admin": 3};
        eq("every role's ID is kept, the admin role's included",
           roleIdsForRoleNames(["admin", "account-member"], roleIds), [3, 1]);
        eq("a name without an ID is left out rather than sent as null",
           roleIdsForRoleNames(["admin", "ghost"], roleIds), [3]);
        """)


def test_an_unchanged_form_sends_nothing(assert_js):
    """The editor sends only what changed; unchanged roles and active status stay out of the body."""
    assert_js("""
        import { userUpdatePayload } from "/js/user-editor.js";
        const roleIds = {"account-member": 1, "admin": 3};
        const user = {
            id: "1", username: "Ada", email: "ada@example.com", timezone: "Europe/Amsterdam",
            active: "true", flexmeasures_roles: [3],
        };
        const fields = (extra) => Object.assign({
            username: "Ada", email: "ada@example.com", timezone: "Europe/Amsterdam",
            active: "on", roles: "admin",
        }, extra);
        const payload = (changed, options) => userUpdatePayload(Object.assign({
            fields: fields(changed), currentRoles: new Set(["admin"]), roleIds, user,
        }, options));

        eq("nothing changed, nothing sent", payload({}), {});
        eq("adding a role sends every role's ID, the admin role's included",
           payload({roles: "admin,account-member"}, {currentRoles: new Set(["admin", "account-member"])}),
           {flexmeasures_roles: [3, 1]});
        eq("changing a detail sends only that detail", payload({username: "Ada Lovelace"}),
           {username: "Ada Lovelace"});
        eq("deactivating the user is sent as a boolean", payload({active: undefined}),
           {active: "false"});
        """)


def test_ones_own_page_leaves_the_security_sensitive_fields_out(assert_js):
    """A self-edit cannot reach the API's own-user rule, because the roles and active status are not sent at all."""
    assert_js("""
        import { userUpdatePayload } from "/js/user-editor.js";
        const roleIds = {"account-member": 1, "admin": 3};
        const user = {
            id: "1", username: "Ada", email: "ada@example.com", timezone: "Europe/Amsterdam",
            active: "true", flexmeasures_roles: [3],
        };
        const selfEdit = (changed) => userUpdatePayload({
            fields: Object.assign({
                username: "Ada", email: "ada@example.com", timezone: "Europe/Amsterdam",
                active: "on", roles: "admin,account-member",
            }, changed),
            currentRoles: new Set(["admin", "account-member"]),
            roleIds,
            user,
            canEditSecurityFields: false,
        });

        eq("neither roles nor active status is sent", selfEdit({}), {});
        eq("another field still changes", selfEdit({email: "ada@example.org"}),
           {email: "ada@example.org"});
        """)
