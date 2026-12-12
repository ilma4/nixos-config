package shared

import (
	"encoding/json"
	"net/http"
	"testing"

	"github.com/cli/cli/v2/internal/authflow"
	"github.com/cli/cli/v2/internal/browser"
	"github.com/cli/cli/v2/internal/gh"
	"github.com/cli/cli/v2/pkg/cmd/auth/shared/gitcredentials"
	"github.com/cli/cli/v2/pkg/iostreams"
	"github.com/stretchr/testify/require"
)

type revokeTransport struct{ t *testing.T }

func (r revokeTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	require.Equal(r.t, http.MethodDelete, req.Method)
	require.Equal(r.t, "api.github.com", req.URL.Host)
	var body map[string]string
	require.NoError(r.t, json.NewDecoder(req.Body).Decode(&body))
	require.Equal(r.t, "fake-access", body["access_token"])
	return &http.Response{StatusCode: http.StatusNoContent, Body: http.NoBody, Request: req}, nil
}

func TestGhTempRevokesOnStorageFailure(t *testing.T) {
	original := http.DefaultTransport
	t.Cleanup(func() { http.DefaultTransport = original })
	http.DefaultTransport = revokeTransport{t}
	ios, _, _, _ := iostreams.Test()
	err := Login(&LoginOptions{
		IO: ios, Config: failingStorageConfig{tinyConfig{}}, Hostname: "github.com",
		Web: true, SecureStorage: true, GitProtocol: "ssh",
		CredentialFlow: &GitCredentialFlow{HelperConfig: &gitcredentials.FakeHelperConfig{}},
		AuthFlow: func(*http.Client, string, *iostreams.IOStreams, string, []string, bool, browser.Browser, bool, bool) (*authflow.AuthResult, error) {
			return &authflow.AuthResult{
				Token: "fake-access", Username: "alice",
				Refreshable: &gh.Credential{Token: "fake-access", RefreshToken: "fake-refresh"},
			}, nil
		},
	})
	require.ErrorContains(t, err, "revoked the newly issued OAuth token")
}
