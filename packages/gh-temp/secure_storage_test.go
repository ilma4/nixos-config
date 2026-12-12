package config

import (
	"errors"
	"testing"

	"github.com/cli/cli/v2/internal/gh"
	"github.com/cli/cli/v2/internal/keyring"
	"github.com/stretchr/testify/require"
)

func TestGhTempIsolation(t *testing.T) {
	const host, user = "github.com", "alice"
	c := newTestAuthConfig(t)
	for _, service := range []string{"gh:github.com", "gh:_refreshable:github.com"} {
		for _, account := range []string{"", user} {
			require.NoError(t, keyring.Set(service, account, "original"))
		}
	}
	_, err := c.Login(host, user, "temporary", "ssh", true)
	require.NoError(t, err)
	token, err := keyring.Get("gh-temp:github.com", user)
	require.NoError(t, err)
	require.Equal(t, "temporary", token)
	_, err = c.cfg.Get([]string{hostsKey, host, oauthTokenKey})
	require.Error(t, err)
	_, err = c.cfg.Get([]string{hostsKey, host, usersKey, user, oauthTokenKey})
	require.Error(t, err)

	cred := gh.Credential{Token: "access", RefreshToken: "refresh"}
	_, err = c.LoginRefreshable(host, user, cred, "ssh", true)
	require.NoError(t, err)
	stored, err := c.TokenForUser(host, user)
	require.NoError(t, err)
	require.Equal(t, cred.RefreshToken, stored.RefreshToken)
	_, err = c.cfg.Get(refreshablePath(host, user))
	require.Error(t, err)
	_, err = keyring.Get("gh-temp:_refreshable:github.com", user)
	require.NoError(t, err)
	require.NoError(t, c.Logout(host, user))
	_, err = keyring.Get("gh-temp:_refreshable:github.com", user)
	require.ErrorIs(t, err, keyring.ErrNotFound)
	for _, service := range []string{"gh:github.com", "gh:_refreshable:github.com"} {
		for _, account := range []string{"", user} {
			token, err := keyring.Get(service, account)
			require.NoError(t, err)
			require.Equal(t, "original", token)
		}
	}
}

func TestGhTempNoFallback(t *testing.T) {
	const host, user = "github.com", "alice"
	c := newTestAuthConfig(t)
	keyring.MockInitWithError(errors.New("locked"))
	cred := gh.Credential{Token: "access", RefreshToken: "refresh"}
	for _, secure := range []bool{true, false} {
		_, err := c.Login(host, user, "temporary", "ssh", secure)
		require.Error(t, err)
		_, err = c.LoginRefreshable(host, user, cred, "ssh", secure)
		require.Error(t, err)
		require.Error(t, c.persistRefreshedCredential(host, user, cred, secure))
		require.Empty(t, c.UsersForHost(host))
	}
}
