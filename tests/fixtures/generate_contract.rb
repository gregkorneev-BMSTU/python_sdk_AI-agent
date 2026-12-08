#!/usr/bin/env ruby
# Run from anywhere with ruby tests/fixtures/generate_contract.rb.
# Uses Ruby's standard library and is only needed when the OpenAPI file changes.
require "digest"
require "json"
require "yaml"

SOURCE = File.expand_path("../../task/Metagraph_Storage_OpenAPI.yaml", __dir__)
OUTPUT = File.join(__dir__, "openapi_contract.json")
ANNOTATIONS = %w[description example].freeze

def project_schema(schema)
  result = schema.reject { |key, _| ANNOTATIONS.include?(key) }
  if result.key?("properties")
    result["properties"] = result["properties"].transform_values { |subschema| project_schema(subschema) }
  end
  %w[items additionalProperties].each do |key|
    result[key] = project_schema(result[key]) if result[key].is_a?(Hash)
  end
  result
end

def json_schema(message)
  return nil unless message.key?("content")

  project_schema(message.fetch("content").fetch("application/json").fetch("schema"))
end

def operations(specification)
  parameter_definitions = specification.fetch("components").fetch("parameters")
  specification.fetch("paths").flat_map do |path, item|
    item.map do |method, operation|
      parameters = operation.fetch("parameters", []).map do |parameter|
        if parameter.key?("$ref")
          parameter = parameter_definitions.fetch(parameter.fetch("$ref").split("/").last)
        end
        parameter.slice("name", "in", "required").merge("schema" => project_schema(parameter.fetch("schema")))
      end
      [
        operation.fetch("operationId"),
        {
          "method" => method.upcase,
          "path" => path,
          "parameters" => parameters,
          "request" => operation.key?("requestBody") ? json_schema(operation.fetch("requestBody")) : nil,
          "responses" => operation.fetch("responses").transform_values { |response| json_schema(response) },
        },
      ]
    end
  end.to_h
end

def write_section(output, name, section)
  output.puts "  #{JSON.generate(name)}: {"
  entries = section.map { |key, value| "    #{JSON.generate(key)}: #{JSON.generate(value)}" }
  output.puts entries.join(",\n")
  output.write "  }"
end

source = File.binread(SOURCE)
specification = YAML.safe_load(source.dup.force_encoding("UTF-8").delete_prefix("\uFEFF"))
schemas = specification.fetch("components").fetch("schemas").transform_values { |schema| project_schema(schema) }
File.open(OUTPUT, "w:UTF-8") do |output|
  output.puts "{"
  output.puts "  \"sourceSha256\": \"#{Digest::SHA256.hexdigest(source)}\","
  write_section(output, "operations", operations(specification))
  output.puts ","
  write_section(output, "schemas", schemas)
  output.puts "\n}"
end
