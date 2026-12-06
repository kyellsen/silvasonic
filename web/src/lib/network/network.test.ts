import * as countries from "countries-and-timezones";
import { describe, expect, it } from "vitest";
import { countryName, countryOptions, countryProposal } from "./country.ts";
import {
  bandLabel,
  formatRate,
  joinable,
  reasonLabel,
  securityLabel,
  uplinkLabel,
} from "./labels.ts";
import { isPlain } from "./transport.ts";

describe("the country the station's time zone proposes", () => {
  it("is the zone's country while none is set", () => {
    expect(countryProposal(countries, "Europe/Berlin", null)).toBe("DE");
  });

  it("is the zone's country where another is set", () => {
    expect(countryProposal(countries, "Europe/Berlin", "FR")).toBe("DE");
  });

  it("is nothing where the set country is the zone's", () => {
    expect(countryProposal(countries, "Europe/Berlin", "DE")).toBeNull();
  });

  it("is nothing where the zone spans the set country too", () => {
    // Europe/Zurich is also the zone of Liechtenstein and of Büsingen in Germany.
    expect(countryProposal(countries, "Europe/Zurich", "LI")).toBeNull();
    expect(countryProposal(countries, "Europe/Zurich", "AT")).toBe("CH");
  });

  it("is nothing for a station without a zone or with one of no country", () => {
    expect(countryProposal(countries, null, null)).toBeNull();
    expect(countryProposal(countries, "UTC", null)).toBeNull();
    expect(countryProposal(countries, "Not/AZone", "DE")).toBeNull();
  });
});

describe("the countries to choose from", () => {
  it("are named in the language of the interface and sorted by name", () => {
    const de = countryOptions(countries, "de");
    expect(de.find((option) => option.value === "DE")?.label).toBe("Deutschland");
    const labels = de.map((option) => option.label);
    expect(labels).toEqual([...labels].sort(new Intl.Collator("de").compare));
    expect(countryOptions(countries, "en").find((o) => o.value === "DE")?.label).toBe("Germany");
  });

  it("name a code the browser does not know by the code", () => {
    expect(countryName("DE", "en")).toBe("Germany");
    expect(countryName("not a code", "en")).toBe("not a code");
  });
});

describe("the network's words", () => {
  it("name the known values and pass an unknown one through", () => {
    expect(uplinkLabel("ethernet")).toBe("Ethernet");
    expect(uplinkLabel("cellular")).toBe("cellular");
    expect(bandLabel("2.4ghz")).toBe("2.4 GHz");
    expect(securityLabel("personal")).toBe("WPA Personal");
    expect(reasonLabel("wrong_password")).toBe("The password was wrong.");
    expect(reasonLabel(null)).toBeNull();
    expect(reasonLabel("radio_lost")).toBe("radio_lost");
  });

  it("let the station join open and personal networks only", () => {
    expect(joinable("open")).toBe(true);
    expect(joinable("personal")).toBe(true);
    expect(joinable("enterprise")).toBe(false);
    expect(joinable("other")).toBe(false);
  });

  it("tell a link rate in Mbit/s", () => {
    expect(formatRate(144_400_000, "en")).toBe("144 Mbit/s");
  });
});

describe("an unencrypted page", () => {
  it("is one served over plain HTTP only", () => {
    expect(isPlain("http:")).toBe(true);
    expect(isPlain("https:")).toBe(false);
  });
});
