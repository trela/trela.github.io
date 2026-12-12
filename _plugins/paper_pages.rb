require "digest"
require "json"

module Jekyll
  class PaperPages < Generator
    priority :normal

    def generate(site)
      members = member_urls(site.collections.fetch("members").docs)
      slugs = {}

      Array(site.data["citations"]).each do |paper|
        year = paper["date"].to_s[/\A\d{4}/]
        slug = paper_slug(paper, year)
        if slugs.key?(slug)
          raise Errors::FatalException,
                "Publication slug #{slug.inspect} is shared by #{slugs[slug].inspect} and " \
                "#{paper['title'].inspect}. Set distinct slugs in the publication sources."
        end
        slugs[slug] = paper["title"]

        authors = Array(paper["authors"]).map do |name|
          { "name" => name, "url" => members[name.strip.downcase] }
        end
        byline = authors.map { |author| author["name"] }.join(", ")
        publisher = paper["publisher"].to_s.strip
        # don't repeat the year when the venue already includes it (e.g. patents, "FCCM 2025")
        venue_year = year.to_s.empty? || publisher.include?(year.to_s) ? nil : year
        venue = [publisher, venue_year].compact.reject(&:empty?).join(", ")
        description = [byline, venue].reject(&:empty?).map do |part|
          part.delete_suffix(".") + "."
        end.join(" ")
        abstract = paper["abstract"].to_s.split.join(" ")
        description = abstract_description(abstract) unless abstract.empty?

        page = PageWithoutAFile.new(site, site.source, "publications/#{slug}", "index.html")
        # The last-modified plugin expects a source file when the sitemap reads this field.
        page.data.delete("last_modified_at")
        page.data.merge!(
          "layout" => "paper",
          "title" => paper["title"],
          "description" => description,
          "paper" => paper,
          "authors" => authors,
          "year" => year
        )
        paper["detail_url"] = page.url
        paper["link_label"] = publication_link_label(paper["link"]) if paper["link"]
        site.pages << page
      end
    end

    private

    def abstract_description(abstract)
      return abstract if abstract.length <= 160

      (abstract[/\A.{1,159}(?= )/] || abstract[0, 159]) + "…"
    end

    def paper_slug(paper, year)
      if paper.key?("slug")
        slug = paper["slug"]
        return slug if slug.is_a?(String) && slug.match?(/\A[a-z0-9-]+\z/)

        raise Errors::FatalException,
              "Invalid publication slug #{slug.inspect} for #{paper['title'].inspect}. Use only a-z, 0-9, and hyphens."
      end

      doi, title, year, type, publisher = [paper["doi"], paper["title"], year, paper["type"], paper["publisher"]]
        .map { |value| value.to_s.unicode_normalize.downcase.split.join(" ") }
      readable = doi.empty? ? [title, year].join(" ") : doi
      prefix = readable.gsub(/[^a-z0-9]+/, "-").delete_prefix("-")[0, 80].delete_suffix("-")
      digest = Digest::SHA256.hexdigest(JSON.generate([doi, title, year, type, publisher]))[0, 12]

      [prefix.empty? ? "paper" : prefix, digest].join("-")
    end

    def member_urls(members)
      matches = Hash.new { |hash, name| hash[name] = [] }
      members.each do |member|
        names = [member.data["name"], *Array(member.data["aliases"])].compact
        names.each { |name| matches[name.strip.downcase] << member.url }
      end
      matches.transform_values { |urls| urls.uniq.one? ? urls.first : nil }
    end

    def publication_link_label(link)
      return "Publisher page (DOI)" if link.match?(%r{\Ahttps?://(?:dx\.)?doi\.org/}i)
      return "Author copy (PDF)" if link.split(/[?#]/, 2).first&.match?(/\.pdf\z/i)

      "Publication page"
    end
  end
end
